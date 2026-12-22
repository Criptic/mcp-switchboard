"""Skills over MCP (extension ``io.modelcontextprotocol/skills``, SEP-2640): what the gateway serves.

Three kinds of skills, all built from local state only (no upstream is started to list them):

* **synthesized** - (off by default, ``generate_skills``) one skill per configured upstream, ``skill://switchboard/<name>/SKILL.md``,
  generated from the config and the cached catalog (description, usage notes, tool summaries
  and how to reach the server through the switchboard meta-tools);
* **local** - every sub-folder of a ``settings.skill_dirs`` entry that holds a ``SKILL.md``,
  served verbatim as ``skill://switchboard-local/<name>/<file>``;
* **upstream** - skills an upstream published through its own ``skills/list``, cached in the
  catalog when the gateway (or ``mcp-switchboard index``) had a session open. URIs are
  namespaced by server: ``skill://<p>/<file>`` becomes ``skill://<server>/<p>/<file>`` and any
  other scheme ``<scheme>://<rest>`` becomes ``skill://<server>/_<scheme>/<rest>``, so the
  skill name stays the last path segment. Frontmatter, digests and sizes pass through
  unchanged (the bytes are unchanged); ``_meta["dev.mcp-switchboard/upstream"]`` names the server.
  Entries that break the spec are dropped (``check_upstream_entry``).

One bad skill never affects the others: every skill is built on its own, and a failing one is
logged and left out.

``SkillIndex`` is a snapshot: the wire entries plus a resolver from a gateway URI to where its
bytes come from (generated text, a local file, or ``(server, upstream URI)``).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import mimetypes
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import yaml

from .catalog import Catalog, ServerCatalog
from .config import Config, ServerSpec

logger = logging.getLogger(__name__)

EXTENSION = "io.modelcontextprotocol/skills"
META_UPSTREAM = "dev.mcp-switchboard/upstream"  # which upstream served a passed-through skill
META_SOURCE = "dev.mcp-switchboard/source"  # "synthesized" | "local" | "upstream"
SYNTH_PREFIX = "switchboard"
LOCAL_PREFIX = "switchboard-local"
SKILL_FILE = "SKILL.md"
SKILL_TTL_MS = 60_000  # no list_changed for skills: clients re-list after this
CACHE_SCOPE = "private"  # built from this user's config and upstreams
MAX_FILES = 512  # spec limits, per skill
MAX_BYTES = 16 * 1024 * 1024
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_UPSTREAM_SKILLS = 500  # per upstream: what is cached and served of its skills/list
MAX_UPSTREAM_BYTES = 2 * 1024 * 1024  # JSON size of those entries
TOOL_SUMMARY_CHARS = 140
SKIPPED_PARTS = ("__pycache__",)  # plus any path part starting with "."

_RESERVED = (SYNTH_PREFIX, LOCAL_PREFIX)  # an upstream of that name must not publish into our namespaces
_URI_SAFE = "/!$&'()*+,;=:@"  # RFC 3986 path characters: everything else in a file name is percent-encoded

_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
# Whitespace, control characters and code points YAML cannot carry in a one-line quoted scalar.
_UNSAFE_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff\ufeff\ufffe\uffff]+")


class SkillError(ValueError):
    """A skill that cannot be served (bad frontmatter, name mismatch, over the limits ...)."""


# --------------------------------------------------------------------------- helpers


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def valid_name(name: object) -> bool:
    """Agent Skills naming: 1-64 of a-z, 0-9 and single inner hyphens."""
    return isinstance(name, str) and len(name) <= MAX_NAME and bool(_NAME_RE.fullmatch(name))


def normalize_name(text: str) -> str | None:
    """A server name as an Agent Skills name (lowercase a-z0-9-, no doubled/edge hyphens, <= 64)."""
    name = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:MAX_NAME].strip("-")
    return name or None


def mime_type(path: str) -> str:
    lower = path.lower()
    if lower.endswith((".md", ".markdown")):
        return "text/markdown"
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


def skill_root(uri: str) -> str | None:
    """``scheme://path/SKILL.md`` -> ``scheme://path`` (None if not a SKILL.md URI)."""
    suffix = "/" + SKILL_FILE
    return uri[: -len(suffix)] if uri.endswith(suffix) and "://" in uri[: -len(suffix)] else None


_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*")  # RFC 3986


def gateway_uri(server: str, upstream_uri: str) -> str | None:
    """Namespaced gateway URI of an upstream skill file (None for a URI without ``scheme://``, or one
    that could walk out of the server's namespace)."""
    scheme, sep, rest = upstream_uri.partition("://")
    if not sep or not rest or not _SCHEME_RE.fullmatch(scheme) or not _plain_path(upstream_uri):
        return None
    if scheme == "skill":
        return f"skill://{server}/{rest}"
    return f"skill://{server}/_{scheme}/{rest}"


# --------------------------------------------------------------------------- frontmatter


class _FrontmatterLoader(yaml.SafeLoader):
    """Safe loader with YAML 1.2 (JSON-like) scalars, as hosts compare frontmatter field by field:
    ``yes``/``on`` and dates stay strings instead of becoming YAML 1.1 booleans and timestamps."""

    yaml_implicit_resolvers: dict[str, Any] = {}


for _tag, _pattern, _first in (
    ("bool", r"true|True|TRUE|false|False|FALSE", "tTfF"),
    ("null", r"~|null|Null|NULL|", ["~", "n", "N", ""]),
    ("int", r"[-+]?(?:0|[1-9][0-9]*)|0x[0-9a-fA-F]+", "-+0123456789"),
    ("float", r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?", "-+.0123456789"),
):
    _FrontmatterLoader.add_implicit_resolver(f"tag:yaml.org,2002:{_tag}", re.compile(rf"^(?:{_pattern})$"), _first)


def parse_frontmatter(text: str) -> dict[str, Any]:
    """The YAML frontmatter of a SKILL.md as a JSON-ready dict; ``SkillError`` if it is unusable."""
    lines = [line.removesuffix("\r") for line in text.removeprefix("\ufeff").split("\n")]
    if lines[0].rstrip() != "---":
        raise SkillError("SKILL.md does not start with '---' frontmatter")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].rstrip() in ("---", "..."))
    except StopIteration:
        raise SkillError("SKILL.md frontmatter is not closed with '---'") from None
    try:
        data = yaml.load("\n".join(lines[1:end]), Loader=_FrontmatterLoader)  # a SafeLoader
        # Only what JSON can carry: no NaN, dates from explicit tags, lone surrogates, recursive aliases.
        encoded = json.dumps(data, allow_nan=False, ensure_ascii=False)
        encoded.encode("utf-8")
        data = json.loads(encoded)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
        raise SkillError(f"invalid YAML frontmatter: {exc}") from None
    if not isinstance(data, dict):
        raise SkillError("frontmatter is not a mapping")
    if not isinstance(data.get("name"), str) or not isinstance(data.get("description"), str):
        raise SkillError("frontmatter needs string 'name' and 'description'")
    if (why := _check_description(data["description"])) is not None:
        raise SkillError(why)
    return data


def _check_description(description: object) -> str | None:
    if not isinstance(description, str) or not description.strip():
        return "frontmatter.description is missing or empty"
    if len(description) > MAX_DESCRIPTION:
        return f"frontmatter.description is longer than {MAX_DESCRIPTION} characters"
    return None


# --------------------------------------------------------------------------- sources


@dataclass(frozen=True)
class Generated:
    """Bytes generated by the gateway (synthesized skills)."""

    data: bytes
    mime: str = "text/markdown"


@dataclass(frozen=True)
class LocalFile:
    path: Path
    mime: str


@dataclass(frozen=True)
class Upstream:
    server: str
    uri: str  # the upstream's own URI


Source = Generated | LocalFile | Upstream


@dataclass
class SkillRecord:
    entry: dict[str, Any]  # wire Skill entry with gateway URIs
    source: str  # "synthesized" | "local" | "upstream"
    server: str | None  # upstream server (synthesized: the server it describes)
    upstream_uri: str | None = None  # passed-through skills: the upstream's SKILL.md URI


@dataclass
class SkillIndex:
    """All skills the gateway serves right now, and where each file's bytes come from."""

    records: list[SkillRecord] = field(default_factory=list)
    files: dict[str, Source] = field(default_factory=dict)
    digests: dict[str, str] = field(default_factory=dict)  # listed digest of each file (not for "dynamic")
    # passed-through skill roots: gateway root -> (server, upstream root), for unlisted/dynamic files
    roots: dict[str, tuple[str, str]] = field(default_factory=dict)
    _by_uri: dict[str, SkillRecord] = field(default_factory=dict)

    @property
    def entries(self) -> list[dict[str, Any]]:
        return [r.entry for r in self.records]

    def skill(self, uri: str) -> SkillRecord | None:
        return self._by_uri.get(uri)

    def resolve(self, uri: str) -> Source | None:
        """Where the bytes of gateway URI ``uri`` come from (None: not a file the gateway serves)."""
        if (source := self.files.get(uri)) is not None:
            return source
        best = max((root for root in self.roots if uri.startswith(root + "/")), key=len, default=None)
        if best is None:
            return None
        server, upstream_root = self.roots[best]
        return Upstream(server, upstream_root + uri[len(best) :])

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for record in self.records:
            out[record.source] = out.get(record.source, 0) + 1
        return out

    def _add(self, record: SkillRecord, files: Mapping[str, Source]) -> bool:
        """Add one skill. Nested skills share files with the enclosing one, so a file URI may appear
        twice as long as both mean the same source."""
        uri = record.entry["uri"]
        clash = [u for u, source in files.items() if self.files.get(u, source) != source]
        if clash or uri in self._by_uri:
            logger.warning("skill %s skipped: URI already served (%s)", uri, clash[:1])
            return False
        self.records.append(record)
        self._by_uri[uri] = record
        self.files.update(files)
        if isinstance(resources := record.entry["resources"], list):
            self.digests.update({r["uri"]: r["digest"] for r in resources})
        return True


# --------------------------------------------------------------------------- synthesized skills


def _description(spec: ServerSpec, tool_names: list[str]) -> str:
    base = " ".join(spec.description.split()).rstrip(".")
    if base:
        text = f"Use when a task involves {spec.name} ({base}). Reached through the switchboard gateway."
    elif tool_names:
        shown = ", ".join(tool_names[:8]) + (", ..." if len(tool_names) > 8 else "")
        text = f"Use when a task needs the {spec.name} MCP server's tools ({shown}) through the switchboard gateway."
    else:
        text = f"Use when a task needs the {spec.name} MCP server through the switchboard gateway."
    text = _UNSAFE_RE.sub(" ", text)  # names and descriptions come from others: keep the YAML one valid line
    if len(text) > MAX_DESCRIPTION:
        text = text[: MAX_DESCRIPTION - 1].rstrip() + "…"
    return text


def synthesized_skill_md(name: str, spec: ServerSpec, cached: ServerCatalog | None, fresh: bool, notes: bool) -> str:
    """SKILL.md text for one upstream (frontmatter values JSON-quoted: valid YAML, exact round trip)."""
    tools = [t for t in cached.tools if spec.tool_allowed(t.name)] if cached is not None and fresh else []
    description = _description(spec, [t.name for t in tools])
    server = json.dumps(spec.name)
    lines = [
        "---",
        f"name: {json.dumps(name)}",
        f"description: {json.dumps(description, ensure_ascii=False)}",
        "---",
        "",
        f"# {spec.name} (through MCP Switchboard)",
        "",
    ]
    if spec.description:
        lines += [spec.description.strip(), ""]
    lines += [
        f"The `{spec.name}` MCP server is not connected directly: it sits behind the switchboard gateway, "
        "which starts it on first use. Its tools are NOT in your tool list; reach them with the switchboard "
        "meta-tools (on the `switchboard` MCP server):",
        "",
        f"1. `describe_tools(server={server}, tools=[\"<tool>\", ...])` returns the exact argument schemas "
        "(and the server's usage notes on first use). Call it before the first `call_tool` of a tool.",
        f"2. `call_tool(server={server}, tool=\"<tool>\", arguments={{...}})` runs one tool.",
        "3. Large results come back in pages: `get_result(call_id, page)`. For long jobs add `detach=true` "
        "to `call_tool` and poll `get_result(call_id)`.",
        f"4. `list_servers()` shows whether `{spec.name}` is running and its last error.",
        "",
    ]
    if spec.dynamic_tools:
        lines += [
            "The tool set changes at runtime (e.g. after a connect call): re-run `describe_tools` after such calls.",
            "",
        ]
    if notes and cached is not None and fresh and cached.instructions:
        lines += ["## Usage notes from the server's authors", "", cached.instructions.strip(), ""]
    if tools:
        lines += [f"## Tools ({len(tools)}, from the cached index)", ""]
        lines += [f"- `{t.name}`" + (f": {s}" if (s := t.summary(TOOL_SUMMARY_CHARS)) else "") for t in tools]
        lines.append("")
    else:
        lines += [
            "## Tools",
            "",
            f"Not indexed yet: `describe_tools(server={server})` starts the server and lists its tools.",
            "",
        ]
    if cached is not None and fresh and (cached.resources or cached.prompts):
        lines += [
            f"It also offers resources/prompts: `list_resources(server={server})`, then "
            "`read_resource(server, uri)` / `get_prompt(server, prompt, arguments)`.",
            "",
        ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- local skill dirs


@dataclass
class _Digested:
    key: tuple[int, int]  # (mtime_ns, size)
    digest: str


class LocalSkills:
    """Scans ``skill_dirs``; file digests are cached by (mtime, size) so re-listing stays cheap."""

    def __init__(self) -> None:
        self._digests: dict[Path, _Digested] = {}
        self._warned: set[str] = set()

    def _warn(self, message: str) -> None:
        if message not in self._warned:  # re-listing must not flood the log
            self._warned.add(message)
            logger.warning(message)

    def _file_digest(self, path: Path, stat: os.stat_result) -> str:
        key = (stat.st_mtime_ns, stat.st_size)
        cached = self._digests.get(path)
        if cached is None or cached.key != key:
            cached = _Digested(key, digest(path.read_bytes()))
            self._digests[path] = cached
        return cached.digest

    def scan(self, dirs: Iterable[Path]) -> list[tuple[SkillRecord, dict[str, Source]]]:
        found: list[tuple[SkillRecord, dict[str, Source]]] = []
        seen: set[str] = set()
        for base in dirs:
            try:
                folders = sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith("."))
            except (OSError, ValueError) as exc:  # ValueError: a NUL character in the path
                self._warn(f"skill_dirs: cannot list {base}; skipped ({exc})")
                continue
            for folder in folders:
                try:
                    # the name on disk: a case-insensitive filesystem also finds "skill.md" as "SKILL.md"
                    names = {p.name for p in folder.iterdir() if p.name.lower() == SKILL_FILE.lower()}
                    if not names:
                        continue
                    if SKILL_FILE not in names:
                        raise SkillError(f"{min(names)} must be named {SKILL_FILE}")
                    record, files = self._load(folder)
                except Exception as exc:  # whatever is wrong with one folder, the others are served
                    self._warn(f"skill {folder} skipped: {exc}")
                    continue
                name = record.entry["frontmatter"]["name"]
                if name in seen:
                    self._warn(f"skill {folder} skipped: another skill dir already serves {name!r}")
                    continue
                seen.add(name)
                found.append((record, files))
        return found

    def _load(self, folder: Path) -> tuple[SkillRecord, dict[str, Source]]:
        frontmatter = parse_frontmatter((folder / SKILL_FILE).read_bytes().decode("utf-8"))
        name = frontmatter["name"]
        if not valid_name(name):
            raise SkillError(f"name {name!r} breaks the Agent Skills naming rules (a-z, 0-9, '-', <= 64)")
        if name != folder.name:
            raise SkillError(f"frontmatter name {name!r} does not match the folder name {folder.name!r}")
        root = folder.resolve()
        resources: list[dict[str, Any]] = []
        files: dict[str, Source] = {}
        total = 0
        for path in sorted(folder.rglob("*")):
            rel = path.relative_to(folder)
            if any(part.startswith(".") or part in SKIPPED_PARTS for part in rel.parts) or not path.is_file():
                continue
            if not path.resolve().is_relative_to(root):
                raise SkillError(f"{rel.as_posix()} points outside the skill folder")
            stat = path.stat()
            total += stat.st_size
            if len(resources) >= MAX_FILES or total > MAX_BYTES:
                raise SkillError(f"over the spec limits ({MAX_FILES} files / {MAX_BYTES} bytes per skill)")
            uri = f"skill://{LOCAL_PREFIX}/{name}/{quote(rel.as_posix(), safe=_URI_SAFE)}"
            resources.append({"uri": uri, "digest": self._file_digest(path, stat), "size": stat.st_size})
            files[uri] = LocalFile(path, mime_type(path.name))
        skill_uri = f"skill://{LOCAL_PREFIX}/{name}/{SKILL_FILE}"
        resources.sort(key=lambda r: (r["uri"] != skill_uri, r["uri"]))
        entry = {
            "uri": skill_uri,
            "frontmatter": frontmatter,
            "resources": resources,
            "_meta": {META_SOURCE: "local"},
        }
        return SkillRecord(entry, "local", None), files


# --------------------------------------------------------------------------- upstream skills


def check_upstream_entry(entry: object) -> str | None:
    """Why an upstream skill entry must not be served (None when it is fine): the spec's rules for
    names, URIs, manifests and per-skill limits, which bind the gateway as the serving side."""
    if not isinstance(entry, Mapping):
        return "not an object"
    uri, frontmatter, resources = entry.get("uri"), entry.get("frontmatter"), entry.get("resources")
    root = skill_root(uri) if isinstance(uri, str) else None
    if not isinstance(uri, str) or root is None:
        return "uri is not a .../SKILL.md URI"
    if not isinstance(frontmatter, Mapping) or not valid_name(frontmatter.get("name")):
        return "frontmatter.name is missing or breaks the Agent Skills naming rules"
    if (why := _check_description(frontmatter.get("description"))) is not None:
        return why
    if root.rpartition("/")[2] != frontmatter["name"]:
        return "last path segment differs from frontmatter.name"
    if not _plain_path(uri):
        return "uri has '.', '..' or encoded path separators"
    if not _SCHEME_RE.fullmatch(uri.partition("://")[0]):
        return "uri has no valid scheme"
    if entry.get("_meta") is not None and not isinstance(entry["_meta"], Mapping):
        return "_meta is not an object"
    if resources == "dynamic":
        return None
    if not isinstance(resources, list):
        return "resources is neither a list nor 'dynamic'"
    if len(resources) > MAX_FILES:
        return f"more than {MAX_FILES} files"
    seen: set[str] = set()
    total = 0
    for item in resources:
        if not isinstance(item, Mapping):
            return "malformed resources entry"
        file_uri, file_digest, size = item.get("uri"), item.get("digest"), item.get("size")
        if not isinstance(file_uri, str) or not file_uri.startswith(root + "/") or not _plain_path(file_uri):
            return "a resource is outside the skill's directory"
        if file_uri in seen:
            return "a resource is listed twice"
        if not isinstance(file_digest, str) or not _DIGEST_RE.fullmatch(file_digest):
            return "malformed resource digest"
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            return "malformed resource size"
        seen.add(file_uri)
        total += size
    if uri not in seen:
        return "resources does not list the SKILL.md"
    if total > MAX_BYTES:
        return f"larger than {MAX_BYTES} bytes"
    return None


def _plain_path(uri: str) -> bool:
    """No segment of ``uri`` can walk out of its directory, also not after percent-decoding."""
    segments = [unquote(segment) for segment in uri.partition("://")[2].split("/")]
    return not any(segment in (".", "..") or "/" in segment or "\\" in segment for segment in segments)


def usable_upstream_skills(server: str, entries: Iterable[object]) -> list[dict[str, Any]]:
    """The entries of an upstream's ``skills/list`` worth caching: valid ones, up to
    ``MAX_UPSTREAM_SKILLS`` entries and ``MAX_UPSTREAM_BYTES`` in total. Drops are logged."""
    kept: list[dict[str, Any]] = []
    total = 0
    for entry in entries:
        if (why := check_upstream_entry(entry)) is not None:
            logger.warning("skill from %s ignored (%s): %s", server, why, repr(entry)[:200])
            continue
        assert isinstance(entry, Mapping)
        size = len(json.dumps(entry, ensure_ascii=False).encode("utf-8", "replace"))
        if len(kept) >= MAX_UPSTREAM_SKILLS or total + size > MAX_UPSTREAM_BYTES:
            logger.warning(
                "skills of %s cut to the first %d (limits: %d skills, %d bytes of entries)",
                server, len(kept), MAX_UPSTREAM_SKILLS, MAX_UPSTREAM_BYTES,
            )  # fmt: skip
            break
        kept.append(dict(entry))
        total += size
    return kept


def _passthrough(server: str, raw: Mapping[str, Any]) -> tuple[SkillRecord, dict[str, Source], str, str] | None:
    upstream_uri: str = raw["uri"]
    mapped_uri = gateway_uri(server, upstream_uri)
    upstream_root = skill_root(upstream_uri)
    if mapped_uri is None or upstream_root is None:
        return None
    mapped_root = skill_root(mapped_uri)
    assert mapped_root is not None
    files: dict[str, Source] = {}
    resources: list[dict[str, Any]] | str = "dynamic"
    if isinstance(raw["resources"], list):
        resources = []
        for item in raw["resources"]:
            uri = gateway_uri(server, item["uri"])
            if uri is None:
                return None
            resources.append({**item, "uri": uri})
            files[uri] = Upstream(server, item["uri"])
    meta = dict(raw.get("_meta") or {})
    meta[META_UPSTREAM] = server
    meta[META_SOURCE] = "upstream"
    entry = {"uri": mapped_uri, "frontmatter": dict(raw["frontmatter"]), "resources": resources, "_meta": meta}
    return SkillRecord(entry, "upstream", server, upstream_uri), files, mapped_root, upstream_root


def upstream_skills(server: str, cached: ServerCatalog | None) -> list[dict[str, Any]]:
    """Valid cached upstream skill entries of ``server`` (raw, upstream URIs)."""
    out = []
    for raw in (cached.skills if cached is not None else None) or []:
        if (why := check_upstream_entry(raw)) is not None:
            logger.info("cached skill of %s ignored (%s): %s", server, why, repr(raw)[:200])
            continue
        out.append(raw)
    return out


# --------------------------------------------------------------------------- the index


def skill_dirs(config: Config) -> list[Path]:
    """``settings.skill_dirs`` as paths (``~`` expanded; relative to the config file's folder)."""
    base = config.path.parent if config.path is not None else Path.cwd()
    out = []
    for raw in config.settings.skill_dirs:
        path = Path(os.path.expandvars(raw))
        with contextlib.suppress(RuntimeError):  # unknown ~user or no home: listing it fails and is logged
            path = path.expanduser()
        out.append(path if path.is_absolute() else base / path)
    return out


def _synthesized_names(specs: Iterable[ServerSpec]) -> dict[str, str]:
    """Server name -> unique skill name. Names that already are valid skill names stay as they are;
    others are normalized and get ``-2``, ``-3`` ... when taken."""
    names = {spec.name: spec.name for spec in specs if valid_name(spec.name)}
    taken = set(names)
    for spec in specs:
        if spec.name in names:
            continue
        base = normalize_name(spec.name) or "server"
        name, number = base, 2
        while name in taken:
            suffix = f"-{number}"
            name, number = base[: MAX_NAME - len(suffix)].rstrip("-") + suffix, number + 1
        names[spec.name] = name
        taken.add(name)
    return names


def _synthesize(
    name: str, spec: ServerSpec, catalog: Catalog, notes: bool
) -> tuple[SkillRecord, dict[str, Source]]:
    text = synthesized_skill_md(name, spec, catalog.get(spec.name), catalog.is_fresh(spec), notes)
    data = text.encode("utf-8", "replace")
    uri = f"skill://{SYNTH_PREFIX}/{name}/{SKILL_FILE}"
    entry = {
        "uri": uri,
        "frontmatter": parse_frontmatter(text),
        "resources": [{"uri": uri, "digest": digest(data), "size": len(data)}],
        "_meta": {META_SOURCE: "synthesized", META_UPSTREAM: spec.name},
    }
    return SkillRecord(entry, "synthesized", spec.name), {uri: Generated(data)}


def build_index(config: Config, catalog: Catalog, local: LocalSkills) -> SkillIndex:
    """Snapshot of every skill the gateway serves (synthesized, local, then upstream)."""
    index = SkillIndex()
    if not config.settings.serve_skills:
        return index
    specs = config.enabled_servers()
    default = config.settings.generate_skills
    synthesized = [spec for spec in specs if (default if spec.skill is None else spec.skill)]
    names = _synthesized_names(synthesized)
    for spec in synthesized:
        try:
            index._add(*_synthesize(names[spec.name], spec, catalog, config.settings.forward_instructions))
        except Exception:
            logger.warning("no synthesized skill for %s", spec.name, exc_info=True)
    for record, files in local.scan(skill_dirs(config)):
        index._add(record, files)
    for spec in specs:
        cached = catalog.get(spec.name)
        if cached is None or not cached.skills or cached.fingerprint != spec.fingerprint():
            continue
        if spec.name.lower() in _RESERVED:
            logger.info("skills of upstream %s not served: the name is the gateway's own skill prefix", spec.name)
            continue
        for raw in upstream_skills(spec.name, cached):
            try:
                built = _passthrough(spec.name, raw)
                if built is not None and index._add(built[0], built[1]):
                    index.roots[built[2]] = (spec.name, built[3])
            except Exception:
                logger.warning("skill of %s skipped", spec.name, exc_info=True)
    return index


def entry_for_upstream(server: str, raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """A valid live ``skills/get`` entry of an upstream, rewritten like the cached ones."""
    built = _passthrough(server, raw)
    return built[0].entry if built is not None else None


def skill_count(catalog: Catalog, spec: ServerSpec) -> int | None:
    """Cached upstream skills of a server (None = never listed / not offered)."""
    cached = catalog.get(spec.name)
    if cached is None or cached.skills is None or not catalog.is_fresh(spec):
        return None
    return len(upstream_skills(spec.name, cached))
