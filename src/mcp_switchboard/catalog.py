"""On-disk cache of upstream tool catalogs, plus offline tool search."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .config import ServerSpec, state_home

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

CATALOG_VERSION = 4
# v2 lacks instructions/server_info, v3 resources/prompts: read as None (unknown)
_READABLE_VERSIONS = (2, 3, CATALOG_VERSION)
LOCK_TIMEOUT = 10.0
MAX_INSTRUCTIONS = 6000
# Keys kept per cached resource / resource template / prompt (MCP wire names).
RESOURCE_KEYS = ("uri", "name", "title", "description", "mimeType")
RESOURCE_TEMPLATE_KEYS = ("uriTemplate", "name", "title", "description", "mimeType")
PROMPT_KEYS = ("name", "title", "description", "arguments")


@dataclass
class ToolEntry:
    """One upstream tool as cached."""

    server: str
    name: str
    description: str
    input_schema: dict
    output_schema: dict | None = None
    annotations: dict | None = None
    title: str | None = None

    def summary(self, max_len: int = 160) -> str:
        """First line / sentence of the description (or the title), truncated with "…"."""
        return _summarize(self.description or self.title or "", max_len)


@dataclass
class ServerCatalog:
    """Cached tool list of one server and how it was obtained.

    ``indexed_at`` is 0 when the tools were never listed under this ``fingerprint``.
    ``error`` is the last failed start; it does not invalidate tools indexed earlier.
    ``instructions`` / ``server_info`` come from the upstream's last InitializeResult.
    ``base_tools`` are the tool names listed right after the server's last start (None when
    unknown): a ``dynamic_tools`` server may have gained others at runtime, which a restart loses.
    ``resources`` / ``resource_templates`` / ``prompts`` are plain dicts with MCP wire keys (see
    ``RESOURCE_KEYS`` …); None = never listed (or the server does not advertise the capability).
    ``skills`` are the valid ``skills/list`` entries of the upstream, with its own URIs
    (io.modelcontextprotocol/skills); [] = none offered, None = never listed.
    """

    server: str
    fingerprint: str
    indexed_at: float
    tools: list[ToolEntry]
    error: str | None = None
    instructions: str | None = None
    server_info: dict | None = None
    base_tools: list[str] | None = None
    resources: list[dict] | None = None
    resource_templates: list[dict] | None = None
    prompts: list[dict] | None = None
    skills: list[dict] | None = None

    def runtime_tools(self) -> list[str]:
        """Cached tools that were not there right after the last start (see ``base_tools``)."""
        if self.base_tools is None:
            return []
        return [t.name for t in self.tools if t.name not in self.base_tools]


@dataclass
class SearchHit:
    """A search result; ``tool`` is None for a server-level hit on an unindexed server.

    ``why``: matched ``field:term`` pairs (fields: name, desc, param, server, tag, server_desc;
    plus ``alias:k8s=kubernetes``, ``exact-name``, ``usage:N``). ``score_parts``: the score split
    into ``match:<query word>``, ``name_coverage``, ``exact_name`` and ``usage`` (sums to ``score``).
    ``base_score``: the score before the usage boost (None = same as ``score``); confidence uses it,
    so how often a tool was called never makes a weak match look certain.
    """

    server: str
    tool: str | None
    score: float
    summary: str
    why: tuple[str, ...] = ()
    score_parts: dict[str, float] = field(default_factory=dict)
    base_score: float | None = None

    @property
    def match_score(self) -> float:
        """The score without the usage boost."""
        return self.score if self.base_score is None else self.base_score


def search_confidence(hits: Sequence[SearchHit]) -> str:
    """"no_match" (no hits), "confident" (top is a tool hit that is alone or whose match score -
    without the usage boost - is >= 1.5x every other hit's) or "ambiguous"."""
    if not hits:
        return "no_match"
    top, rest = hits[0], hits[1:]
    if top.tool is not None and (not rest or top.match_score >= 1.5 * max(h.match_score for h in rest)):
        return "confident"
    return "ambiguous"


def _clean_items(items: Iterable[Mapping] | None, keys: tuple[str, ...]) -> list[dict] | None:
    """Keep the known keys with non-None values (None stays None = not listed)."""
    if items is None:
        return None
    return [{k: item[k] for k in keys if item.get(k) is not None} for item in items]


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`\"'(])")
_BLOCK_START = re.compile(r"^(?:[-*•>|#]|\d+[.)]\s|[\w ]{1,30}:$)")  # list item, quote, table, "Args:"
WRAPPED_LINE_CHARS = 40  # a line at least this long that ends mid-sentence was hard-wrapped


def _summarize(text: str, max_len: int) -> str:
    """The description's first sentence (whitespace collapsed), cut to ``max_len`` with "…".

    Hard-wrapped docstrings continue the sentence on the next line: a long line ending without
    sentence punctuation is joined with the following ones, up to a blank line or a list/section.
    """
    lines = [line.strip() for line in text.strip().splitlines()]
    first = lines[0] if lines else ""
    for line in lines[1:]:
        last_line = first.rsplit("\n", 1)[-1]
        if (
            not line
            or _SENTENCE_END.search(first)
            or first.endswith((".", "!", "?", ":"))
            or len(last_line) < WRAPPED_LINE_CHARS
            or _BLOCK_START.match(line)
        ):
            break
        first += "\n" + line
    first = _SENTENCE_END.split(" ".join(first.split()), maxsplit=1)[0]
    first = " ".join(first.split())
    if len(first) > max_len:
        first = first[: max(max_len - 1, 0)].rstrip() + "…"
    return first


class Catalog:
    """Tool catalogs of all servers, persisted as JSON at ``state_home()/cache/catalog.json``.

    Mutations hold a lock file across re-reading, changing and writing the file, so several
    processes (gateways, the CLI) sharing one cache do not discard each other's entries.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else state_home() / "cache" / "catalog.json"
        self._servers: dict[str, ServerCatalog] = {}
        self.load()

    def load(self) -> None:
        """(Re)load from disk; a missing or corrupt file yields an empty catalog.

        The new state replaces the old in one assignment, so readers on other threads
        never see a half-loaded catalog.
        """
        servers: dict[str, ServerCatalog] = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version") in _READABLE_VERSIONS:
                for name, entry in data["servers"].items():
                    servers[name] = ServerCatalog(
                        server=name,
                        fingerprint=str(entry["fingerprint"]),
                        indexed_at=float(entry["indexed_at"]),
                        tools=[ToolEntry(**tool) for tool in entry["tools"]],
                        error=entry.get("error"),
                        instructions=entry.get("instructions"),
                        server_info=entry.get("server_info"),
                        base_tools=entry.get("base_tools"),
                        resources=entry.get("resources"),
                        resource_templates=entry.get("resource_templates"),
                        prompts=entry.get("prompts"),
                        skills=entry.get("skills"),
                    )
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            servers = {}
        self._servers = servers

    def save(self) -> None:
        """Write the catalog atomically (temp file + ``os.replace``)."""
        payload = {
            "version": CATALOG_VERSION,
            "servers": {
                name: {
                    "fingerprint": cat.fingerprint,
                    "indexed_at": cat.indexed_at,
                    "error": cat.error,
                    "instructions": cat.instructions,
                    "server_info": cat.server_info,
                    "base_tools": cat.base_tools,
                    "resources": cat.resources,
                    "resource_templates": cat.resource_templates,
                    "prompts": cat.prompts,
                    **({"skills": cat.skills} if cat.skills is not None else {}),
                    "tools": [asdict(tool) for tool in cat.tools],
                }
                for name, cat in self._servers.items()
            },
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".catalog.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=1)
            _replace_with_retry(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get(self, server: str) -> ServerCatalog | None:
        return self._servers.get(server)

    def is_fresh(self, spec: ServerSpec) -> bool:
        """Tools were listed with the current launch fingerprint (a later failed start is ignored)."""
        cat = self._servers.get(spec.name)
        return cat is not None and cat.indexed_at > 0 and cat.fingerprint == spec.fingerprint()

    def update(
        self,
        server: str,
        fingerprint: str,
        tools: list[ToolEntry],
        *,
        instructions: str | None = None,
        server_info: dict | None = None,
        at_start: bool = False,
        resources: Iterable[Mapping] | None = None,
        resource_templates: Iterable[Mapping] | None = None,
        prompts: Iterable[Mapping] | None = None,
    ) -> None:
        """Store a fresh tool list (plus the upstream's instructions and identity) and save.

        ``at_start``: listed right after the server started, so these tools are its ``base_tools``
        (otherwise the recorded base set is kept). Instructions longer than ``MAX_INSTRUCTIONS``
        characters are cut with "…". ``resources`` / ``resource_templates`` / ``prompts``: dicts
        with MCP wire keys (extra keys dropped); None keeps what is cached under the same
        fingerprint (a tools-only re-list), ``[]`` records "none". Cached skills are kept under the
        same fingerprint, too (see ``update_skills``).
        """
        listed = {
            "resources": _clean_items(resources, RESOURCE_KEYS),
            "resource_templates": _clean_items(resource_templates, RESOURCE_TEMPLATE_KEYS),
            "prompts": _clean_items(prompts, PROMPT_KEYS),
            "skills": None,
        }
        if instructions is not None and len(instructions) > MAX_INSTRUCTIONS:
            instructions = instructions[: MAX_INSTRUCTIONS - 1].rstrip() + "…"
        indexed_at = time.time()

        def apply() -> None:
            previous = self._servers.get(server)
            if at_start:
                base: list[str] | None = [t.name for t in tools]
            else:
                base = previous.base_tools if previous is not None and previous.fingerprint == fingerprint else None
            same = previous is not None and previous.fingerprint == fingerprint
            extra = {k: v if v is not None or not same else getattr(previous, k) for k, v in listed.items()}
            self._servers[server] = ServerCatalog(
                server, fingerprint, indexed_at, list(tools), None, instructions or None, server_info, base, **extra
            )

        self._mutate(apply)

    def update_skills(self, server: str, fingerprint: str, change: Callable[[list[dict]], list[dict]]) -> None:
        """Replace the cached skills of ``server`` with ``change(current ones)`` and save.

        No-op when the server's cached launch fingerprint is another one (or it is not cached).
        """

        def apply() -> None:
            current = self._servers.get(server)
            if current is not None and current.fingerprint == fingerprint:
                self._servers[server] = replace(current, skills=change(list(current.skills or [])))

        self._mutate(apply)

    def record_error(self, server: str, fingerprint: str, error: str) -> None:
        """Record a failed start and save.

        Tools indexed under the same fingerprint stay fresh: start failures are often
        specific to one environment or moment, and other processes share this cache.
        """

        def apply() -> None:
            previous = self._servers.get(server)
            if previous is not None and previous.fingerprint == fingerprint:
                self._servers[server] = ServerCatalog(
                    server,
                    fingerprint,
                    previous.indexed_at,
                    previous.tools,
                    error,
                    previous.instructions,
                    previous.server_info,
                    previous.base_tools,
                    previous.resources,
                    previous.resource_templates,
                    previous.prompts,
                    previous.skills,
                )
            else:
                self._servers[server] = ServerCatalog(server, fingerprint, 0.0, [], error)

        self._mutate(apply)

    def drop(self, server: str) -> None:
        """Forget ``server`` and save."""
        self._mutate(lambda: self._servers.pop(server, None))

    def find_tool(self, server: str, tool: str) -> ToolEntry | None:
        cat = self._servers.get(server)
        if cat is None:
            return None
        return next((t for t in cat.tools if t.name == tool), None)

    def _mutate(self, apply: Callable[[], object]) -> None:
        """Re-read, change and save under the lock; on failure the change is still kept in memory."""
        applied = False
        try:
            with _file_lock(self.path.with_name(self.path.name + ".lock")):
                self.load()
                apply()
                applied = True
                self.save()
        except OSError:
            if not applied:
                apply()
            raise

    def search(
        self,
        query: str,
        servers: Sequence[ServerSpec],
        limit: int = 10,
        *,
        usage: Mapping[tuple[str, str], int] | None = None,
        aliases: Mapping[str, str] | None = None,
        usage_boost: float = 0.5,
    ) -> list[SearchHit]:
        """BM25-style search over the given servers; see DESIGN.md for the scoring fields.

        ``aliases`` (term or phrase -> expansion) add the expansion as an equal-weight alternative
        of a query word (or of the run of query words matching a multi-word / kebab / snake /
        camelCase alias key). ``usage`` ((server, tool) -> call count) multiplies the score of a
        tool that matched on its own name, description or parameters by
        ``1 + min(usage_boost * log1p(count), USAGE_MAX_BOOST)``; server-level-only matches get no boost.
        """
        groups = _query_groups(query, aliases)
        if not groups or limit <= 0:
            return []
        query_weights = _flat_weights(groups)
        query_key = _name_key(query)
        used_aliases = _used_aliases(query, aliases)
        alias_why = tuple(f"alias:{word}={expansion}" for word, expansion in used_aliases.items())
        display = _display_words(" ".join((query, *used_aliases.values())))

        docs: list[_Doc] = []
        for spec in servers:
            server_fields = (
                ("server", _tokens(spec.name), 2.0),
                ("tag", _tokens(" ".join(spec.tags)), 2.0),
                ("server_desc", _tokens(spec.description), 1.0),
            )
            if not self.is_fresh(spec):
                summary = _summarize(spec.description, 160)
                docs.append(_Doc(spec.name, None, *_weighted(*server_fields), summary))
                continue
            for tool in self._servers[spec.name].tools:
                if not spec.tool_allowed(tool.name):
                    continue
                params = (tool.input_schema or {}).get("properties") or {}
                weighted = _weighted(
                    ("name", _tokens(tool.name), 3.0),
                    ("desc", _tokens(f"{tool.title or ''} {tool.description}"), 1.0),
                    ("param", _tokens(" ".join(params) if isinstance(params, dict) else ""), 1.0),
                    *server_fields,
                )
                docs.append(_Doc(spec.name, tool.name, *weighted, tool.summary()))
        if not docs:
            return []

        doc_freq: Counter[str] = Counter()
        for doc in docs:
            doc_freq.update(doc.terms.keys())
        avg_len = sum(doc.length for doc in docs) / len(docs) or 1.0

        def term_score(doc: _Doc, term: str) -> float:
            tf = doc.terms.get(term, 0.0)
            if not tf:
                return 0.0
            df = doc_freq[term]
            idf = math.log(1 + (len(docs) - df + 0.5) / (df + 0.5))
            return idf * tf * (_K1 + 1) / (tf + _K1 * (1 - _B + _B * doc.length / avg_len))

        hits: list[SearchHit] = []
        for doc in docs:
            # Each query word counts once: its best match among itself and its synonyms.
            parts: dict[str, float] = {}
            why: list[str] = []
            tool_match = False  # matched on the tool's own fields, not only its server's
            for word, group in groups:
                weight, terms = max(
                    ((w * sum(term_score(doc, t) for t in ts), ts) for ts, w in group), key=lambda x: x[0]
                )
                if weight > 0:
                    parts[f"match:{word}"] = weight
                    fields = [(f, t) for t in terms for f in doc.fields.get(t, ())]
                    why += [f"{f}:{display.get(t, t)}" for f, t in fields]
                    tool_match = tool_match or any(f in _TOOL_FIELDS for f, _t in fields)
            score = sum(parts.values())
            if score <= 0:
                continue
            if doc.tool is not None:
                coverage = score * _name_coverage(doc.tool, query_weights)
                if coverage:
                    parts["name_coverage"] = coverage
                score += coverage
                if _name_key(doc.tool) == query_key:
                    parts["exact_name"] = score + 10
                    score = score * 2 + 10
                    why.append("exact-name")
            base = score
            if doc.tool is not None and tool_match:
                count = (usage or {}).get((doc.server, doc.tool), 0)
                if count > 0 and usage_boost > 0:
                    parts["usage"] = score * min(usage_boost * math.log1p(count), USAGE_MAX_BOOST)
                    score += parts["usage"]
                    why.append(f"usage:{count}")
            matched = {w.partition(":")[2] for w in why}
            used = tuple(a for a in alias_why if any(display.get(t, t) in matched for t in _alias_terms(a)))
            hits.append(
                SearchHit(
                    doc.server,
                    doc.tool,
                    round(score, 4),
                    doc.summary,
                    why=tuple(dict.fromkeys([*used, *why])),
                    score_parts={k: round(v, 4) for k, v in parts.items()},
                    base_score=round(base, 4),
                )
            )

        hits.sort(key=lambda h: (-h.score, h.server, h.tool or ""))
        return hits[:limit]


@contextmanager
def _file_lock(path: Path, timeout: float = LOCK_TIMEOUT) -> Iterator[None]:
    """Exclusive inter-process lock on ``path`` (created if needed); TimeoutError when busy too long."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as fh:
        fd = fh.fileno()
        deadline = time.monotonic() + timeout
        while True:
            try:
                if sys.platform == "win32":
                    fh.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{path} is locked by another process") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            if sys.platform == "win32":
                fh.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)


def _replace_with_retry(src: str, dst: Path, attempts: int = 10) -> None:
    """``os.replace``, retrying briefly: on Windows a concurrent reader can block it."""
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


# --------------------------------------------------------------------------- search internals

_K1 = 1.2
_B = 0.75
_SYNONYM_WEIGHT = 0.6
_TOOL_FIELDS = frozenset({"name", "desc", "param"})  # fields of the tool itself (usage boost needs one)
USAGE_MAX_BOOST = 1.0  # the usage boost at most doubles a tool's match score

_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "for", "from", "how",
        "i", "in", "into", "is", "it", "me", "my", "of", "on", "or", "so", "that", "the",
        "this", "to", "use", "using", "via", "want", "what", "when", "which", "with", "you",
        "your",
    }
)  # fmt: skip

# Each group lists interchangeable words; a query word also matches its group (weaker).
_SYNONYM_GROUPS = (
    "create new open add make",
    "delete remove destroy drop erase",
    "update edit modify change patch",
    "get fetch retrieve read show view load",
    "search find lookup locate grep",
    "list enumerate browse",
    "run execute exec invoke",
    "write save store put",
    "send post publish",
    "navigate visit goto open browse",
    "screenshot capture",
    "page webpage website site web url",
    "sql database db",
    "repo repository",
    "issue ticket bug",
    "directory dir folder",
    "file document",
    "message msg chat",
    "email mail",
    "image picture photo",
    "click press tap",
    "comment reply",
)
_PHRASE_SYNONYMS = {"pr": "pull request", "prs": "pull request", "mr": "merge request"}


def _stem(word: str) -> str:
    """Very light, deterministic suffix stripping (plurals, -ing, -ed, trailing -e)."""
    if word.isdigit() or len(word) <= 3:
        return word
    if word.endswith("ies") and len(word) > 4:
        word = word[:-3] + "y"
    elif word.endswith("es") and word[:-2].endswith(("s", "x", "z", "ch", "sh")):
        word = word[:-2]
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    elif word.endswith("ing") and len(word) >= 6:
        word = word[:-3]
    elif word.endswith("ed") and len(word) >= 5:
        word = word[:-2]
    if word.endswith("e") and len(word) > 3:
        word = word[:-1]
    return word


def _words(text: str) -> list[str]:
    """Lower-cased words, splitting camelCase, snake_case, kebab-case and punctuation."""
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return [w for w in re.split(r"[\W_]+", text.lower()) if w]


def _tokens(text: str) -> list[str]:
    return [_stem(w) for w in _words(text) if w not in _STOPWORDS and len(w) > 1]


def _build_synonyms() -> dict[str, frozenset[str]]:
    table: dict[str, set[str]] = {}
    for group in _SYNONYM_GROUPS:
        stems = {_stem(w) for w in group.split()}
        for stem in stems:
            table.setdefault(stem, set()).update(stems - {stem})
    return {k: frozenset(v) for k, v in table.items()}


_SYNONYMS = _build_synonyms()


_Group = list[tuple[tuple[str, ...], float]]  # alternatives (terms, weight) for one query word


def _alias_table(aliases: Mapping[str, str] | None) -> dict[tuple[str, ...], str]:
    """Alias key words (normalized like the query: lower case, split on camelCase/-/_/spaces) -> expansion."""
    table: dict[tuple[str, ...], str] = {}
    for key, expansion in (aliases or {}).items():
        if words := tuple(_words(key)):
            table[words] = expansion
    return table


def _segments(query: str, aliases: Mapping[str, str] | None) -> list[tuple[str, str | None]]:
    """The query's words as (word or alias phrase, expansion or None); at each position the
    longest alias key matching the following words wins."""
    table = _alias_table(aliases)
    longest = max((len(k) for k in table), default=0)
    words = _words(query)
    out: list[tuple[str, str | None]] = []
    index = 0
    while index < len(words):
        for size in range(min(longest, len(words) - index), 0, -1):
            key = tuple(words[index : index + size])
            if key in table:
                out.append((" ".join(key), table[key]))
                index += size
                break
        else:
            out.append((words[index], None))
            index += 1
    return out


def _used_aliases(query: str, aliases: Mapping[str, str] | None) -> dict[str, str]:
    return {label: expansion for label, expansion in _segments(query, aliases) if expansion is not None}


def _display_words(text: str) -> dict[str, str]:
    """Stem -> a readable word for ``why``: words of ``text`` first, then synonym-table words."""
    table: dict[str, str] = {}
    for word in [*_words(text), *" ".join((*_SYNONYM_GROUPS, *_PHRASE_SYNONYMS.values())).split()]:
        table.setdefault(_stem(word), word)
    return table


def _alias_terms(why: str) -> list[str]:
    """Stems of an ``alias:word=expansion`` explanation's expansion."""
    return _tokens(why.partition("=")[2])


def _query_groups(query: str, aliases: Mapping[str, str] | None = None) -> list[tuple[str, _Group]]:
    """Per distinct query word: (word, alternatives) — its stem (weight 1), its synonyms (lower
    weight) and, for an alias, the expansion (weight 1, its synonyms lower).

    A phrase ("pr" -> "pull request", multi-word alias expansions) is one alternative matching
    all its words. Aliases match whole query words before stop-word filtering.
    """
    groups: dict[str, tuple[str, _Group]] = {}  # dedupe key (alias word / stem) -> (query word, group)

    def alternatives(term: str, weight: float) -> _Group:
        group: _Group = [((term,), weight)]
        group += [((synonym,), _SYNONYM_WEIGHT * weight) for synonym in sorted(_SYNONYMS.get(term, ()))]
        if phrase := _PHRASE_SYNONYMS.get(term):
            group.append((tuple(_tokens(phrase)), _SYNONYM_WEIGHT * weight))
        return group

    for word, expansion in _segments(query, aliases):
        if expansion is not None:
            key = word
            if key in groups:
                continue
            group: _Group = []
            if " " in word:  # a phrase alias: its own words, all together, are one alternative
                if own := tuple(dict.fromkeys(_tokens(word))):
                    group.append((own, 1.0))
            elif word not in _STOPWORDS and len(word) > 1:
                group += alternatives(_stem(word), 1.0)
            terms = tuple(dict.fromkeys(_tokens(expansion)))
            if len(terms) == 1:
                group += alternatives(terms[0], 1.0)
            elif terms:
                group.append((terms, 1.0))
            if group:
                groups[key] = (word, group)
            continue
        if word in _STOPWORDS or len(word) <= 1:
            continue
        term = _stem(word)
        if term not in groups:
            groups[term] = (word, alternatives(term, 1.0))
    return list(groups.values())


def _flat_weights(groups: list[tuple[str, _Group]]) -> dict[str, float]:
    """Best weight of every term any query word can match."""
    weights: dict[str, float] = {}
    for _, group in groups:
        for terms, weight in group:
            for term in terms:
                weights[term] = max(weights.get(term, 0.0), weight)
    return weights


def _name_key(text: str) -> str:
    return " ".join(_words(text))


def _name_coverage(tool_name: str, query_weights: dict[str, float]) -> float:
    """Weighted share of the tool name's words that the query mentions (0..1)."""
    name_terms = set(_tokens(tool_name))
    if not name_terms:
        return 0.0
    return sum(query_weights.get(t, 0.0) for t in name_terms) / len(name_terms)


def _weighted(*fields: tuple[str, Iterable[str], float]) -> tuple[dict[str, float], dict[str, tuple[str, ...]]]:
    """(term -> summed field weight over all occurrences, term -> labels of fields containing it)."""
    counts: dict[str, float] = {}
    where: dict[str, dict[str, None]] = {}
    for label, tokens, weight in fields:
        for token in tokens:
            counts[token] = counts.get(token, 0.0) + weight
            where.setdefault(token, {})[label] = None
    return counts, {t: tuple(labels) for t, labels in where.items()}


@dataclass
class _Doc:
    server: str
    tool: str | None
    terms: dict[str, float]
    fields: dict[str, tuple[str, ...]]
    summary: str
    length: float = field(init=False)

    def __post_init__(self) -> None:
        self.length = float(sum(self.terms.values()))
