"""Register the gateway with agent clients and import their existing MCP servers.

Every write backs the original file up to ``state_home()/backups/`` first and replaces it
atomically (through a symlink, never over it). Only the MCP-server section of a client file
is touched: other JSON keys keep their values and order. Codex's TOML is edited as text,
table by table, so comments and unrelated tables survive; every edit is re-parsed and
refused if anything but the edited entry would change. JSON files with comments (JSONC)
are read, but refused for writing, since rewriting them would drop the comments.

Imported values are translated into switchboard syntax: the client's own variable
references become ``${VAR}``, every other ``$`` is escaped as ``$$``. Entries the gateway
cannot run as configured (OAuth or dynamic auth headers, editor-only variables, envFile)
are skipped with a reason and stay in the client.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from importlib import metadata
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

import tomlkit
import tomlkit.exceptions

from mcp_switchboard.config import (
    load_secrets,
    Config,
    ServerSpec,
    default_config_path,
    load_config,
    save_server,
    state_home,
)

CLIENTS = ("claude", "codex", "cursor", "gemini", "vscode", "t3")  # t3: print instructions only
PACKAGE = "mcp-switchboard"  # the console command (and the import package, with "_")
DISTRIBUTION = "mcp-switchboard-gateway"  # the name in pyproject.toml (not registered on PyPI yet)
# What ``uvx --from`` runs when the package's origin is unknown. Never the bare distribution name: while
# it is unregistered, anyone could publish a package under it.
GIT_SOURCE = "git+https://github.com/Criptic/mcp-switchboard"
GATEWAY_STARTUP_TIMEOUT = 60  # seconds a client should wait for the gateway itself to come up

# Top-level key holding the server table in each JSON-based client file.
_JSON_KEYS = {"claude": "mcpServers", "cursor": "mcpServers", "gemini": "mcpServers", "vscode": "servers"}
_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")
_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# One '$' token of a client-native string: ${...}, $NAME or a lone '$'.
_DOLLAR_RE = re.compile(r"\$\{([^}]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)|\$")
_EDITORS = ("cursor", "vscode")  # clients that resolve ${workspaceFolder}, ${env:VAR}, ...
# Keys of remote entries whose auth the client performs itself (OAuth, header helper scripts).
_CLIENT_AUTH_KEYS = ("oauth", "auth", "authProviderType", "headersHelper")
_OAUTH_REASON = (
    "remote server without static auth headers (most likely OAuth handled by the client), which the "
    "switchboard cannot do; keep it in the client, or add it with `mcp-switchboard add NAME --url URL` "
    "if it needs no authentication"
)

T3_INSTRUCTIONS = """\
T3 Code manages MCP servers in its own settings (Settings -> MCP servers), not in a file
this tool edits. Add a stdio server there named "{name}" with:
  command: {command}
  args:    {args}
Then remove the individual servers you imported into switchboard from T3's list."""


class ClientError(Exception):
    """Unsupported client/scope or an unreadable client config file."""


@dataclass
class ClientTarget:
    client: str
    path: Path  # config file it edits
    scope: str  # "user" | "project"


@dataclass
class InstallResult:
    client: str
    action: Literal["added", "updated", "unchanged", "removed", "absent", "instructions"]
    path: Path | None = None
    entry: dict[str, Any] | None = None  # the gateway entry written (install only)
    backup: Path | None = None
    dry_run: bool = False
    message: str = ""


@dataclass
class ImportResult:
    client: str
    source: Path
    config_path: Path
    imported: list[ServerSpec] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)  # client entry name -> reason
    removed: list[str] = field(default_factory=list)  # entries removed (or, in dry-run, to remove)
    backup: Path | None = None
    dry_run: bool = False


# --------------------------------------------------------------------------- targets


def client_target(client: str, *, scope: str = "user", project_dir: Path | None = None) -> ClientTarget:
    """Resolve the config file ``client`` reads for ``scope``."""
    if client not in CLIENTS:
        raise ClientError(f"unknown client {client!r}; expected one of: {', '.join(CLIENTS)}")
    if scope not in ("user", "project"):
        raise ClientError(f"unknown scope {scope!r}; expected 'user' or 'project'")
    home = Path.home()
    project = (project_dir or Path.cwd()).resolve()
    match client, scope:
        case "claude", "user":
            config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
            path = Path(config_dir) / ".claude.json" if config_dir else home / ".claude.json"
        case "claude", "project":
            path = project / ".mcp.json"
        case "codex", "user":
            codex_home = os.environ.get("CODEX_HOME")
            path = (Path(codex_home) if codex_home else home / ".codex") / "config.toml"
        case "cursor", "user":
            path = home / ".cursor" / "mcp.json"
        case "cursor", "project":
            path = project / ".cursor" / "mcp.json"
        case "gemini", "user":
            path = home / ".gemini" / "settings.json"
        case "gemini", "project":
            path = project / ".gemini" / "settings.json"
        case "vscode", "project":
            path = project / ".vscode" / "mcp.json"
        case "t3", _:
            raise ClientError("t3 keeps MCP servers in its own settings UI; there is no file to edit")
        case _:
            raise ClientError(f"{client} does not support --scope {scope}")
    return ClientTarget(client, path, scope)


def detected_clients(*, scope: str = "user", project_dir: Path | None = None) -> list[str]:
    """File-backed clients that look installed: config file/dir present or executable on PATH."""
    executables = {"claude", "codex", "cursor", "gemini"}  # CLI name == client name
    found = []
    for client in CLIENTS:
        try:
            target = client_target(client, scope=scope, project_dir=project_dir)
        except ClientError:
            continue
        # ~/.claude.json and .mcp.json sit directly in home / project; the others in a client dir.
        marker = target.path if client == "claude" else target.path.parent
        on_path = scope == "user" and client in executables and shutil.which(client)
        if marker.exists() or on_path:
            found.append(client)
    return found


# --------------------------------------------------------------------------- launch command


def gateway_launch(profile: str | None = None, *, config_path: Path | None = None) -> tuple[str, list[str]]:
    """Command + args that start the gateway, launchable by clients without a shell.

    Order: installed ``mcp-switchboard`` executable (absolute path) → ``uv run --directory
    <root>`` for a source checkout → ``uvx --from <source> mcp-switchboard``.
    """
    serve = ["serve"]
    if profile:
        serve += ["--profile", profile]
    if config_path:
        serve += ["--config", str(Path(config_path).resolve())]
    root = _source_root()
    exe = shutil.which(PACKAGE)
    if exe and not (root and Path(exe).resolve().is_relative_to(root)):
        return str(Path(exe).resolve()), serve
    if root:
        return shutil.which("uv") or "uv", ["run", "--directory", str(root), PACKAGE, *serve]
    return shutil.which("uvx") or "uvx", ["--from", _package_source(), PACKAGE, *serve]


def _source_root() -> Path | None:
    """Project root when running from a source checkout (editable/dev install), else None."""
    here = Path(__file__).resolve()
    if "site-packages" in here.parts:
        return None
    root = here.parents[2]
    pyproject = root / "pyproject.toml"
    if pyproject.is_file() and f'name = "{DISTRIBUTION}"' in pyproject.read_text(encoding="utf-8"):
        return root
    return None


def _package_source() -> str:
    """``uvx --from`` source: the local path this package was installed from, or the git repository."""
    try:
        direct_url = metadata.distribution(DISTRIBUTION).read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        direct_url = None
    if direct_url:
        url = json.loads(direct_url).get("url", "")
        if url.startswith("file:"):
            path = unquote(urlparse(url).path)
            if sys.platform == "win32" and re.match(r"^/[A-Za-z]:", path):
                path = path[1:]
            return str(Path(path))
    return GIT_SOURCE


def is_gateway_spec(spec: ServerSpec) -> bool:
    """True if ``spec`` launches the switchboard gateway itself."""
    if spec.transport != "stdio" or "serve" not in spec.args:
        return False
    tokens = [spec.command or "", *spec.args]
    return any(Path(t).name.lower().removesuffix(".exe").removesuffix(".cmd") == PACKAGE for t in tokens)


# --------------------------------------------------------------------------- install / uninstall


def install(
    client: str,
    *,
    name: str = "switchboard",
    profile: str | None = None,
    scope: str = "user",
    project_dir: Path | None = None,
    dry_run: bool = False,
    config_path: Path | None = None,
) -> InstallResult:
    """Add (or update) the gateway entry ``name`` in ``client``'s config."""
    if config_path is None and os.environ.get("MCP_SWITCHBOARD_CONFIG"):
        config_path = default_config_path()  # clients may not pass the variable on to the gateway
    command, args = gateway_launch(profile, config_path=config_path)
    if client == "t3":
        message = T3_INSTRUCTIONS.format(name=name, command=command, args=json.dumps(args))
        return InstallResult(client, "instructions", dry_run=dry_run, message=message)
    target = client_target(client, scope=scope, project_dir=project_dir)
    config = load_config(config_path)
    doc = _ClientFile.load(target)
    current = doc.servers().get(name)
    entry = _merge_entry(current, _gateway_entry(client, command, args, config))
    if current == entry:
        return InstallResult(client, "unchanged", target.path, entry, dry_run=dry_run)
    action: Literal["added", "updated"] = "added" if current is None else "updated"
    doc.set(name, entry)
    backup = None if dry_run else doc.save()
    return InstallResult(client, action, target.path, entry, backup, dry_run)


def uninstall(
    client: str,
    *,
    name: str = "switchboard",
    scope: str = "user",
    project_dir: Path | None = None,
    dry_run: bool = False,
) -> InstallResult:
    """Remove the gateway entry ``name`` from ``client``'s config."""
    if client == "t3":
        message = f'Remove the "{name}" server in T3 Code: Settings -> MCP servers.'
        return InstallResult(client, "instructions", dry_run=dry_run, message=message)
    target = client_target(client, scope=scope, project_dir=project_dir)
    doc = _ClientFile.load(target)
    if not doc.delete(name):
        return InstallResult(client, "absent", target.path, dry_run=dry_run)
    backup = None if dry_run else doc.save()
    return InstallResult(client, "removed", target.path, backup=backup, dry_run=dry_run)


def forwarded_env_vars(config: Config) -> list[str]:
    """Variables the gateway needs from its client: every ``${VAR}`` in the config, plus state home."""
    names: set[str] = set().union(*(spec.env_references() for spec in config.servers.values()))
    names -= set(load_secrets())  # the gateway reads those from secrets.env itself
    if os.environ.get("MCP_SWITCHBOARD_HOME"):
        names.add("MCP_SWITCHBOARD_HOME")
    return sorted(names)


def codex_unforwarded_vars(config: Config) -> dict[str, list[str]]:
    """Codex gateway entries (by name) and the needed variables they do not pass to the gateway.

    Codex starts MCP servers with only a fixed set of system variables plus the entry's
    ``env_vars``/``env``; anything else is invisible to the gateway and its upstreams.
    """
    target = client_target("codex")
    if not target.path.exists():
        return {}
    needed = set(forwarded_env_vars(config))
    missing = {}
    for name, raw in _ClientFile.load(target).servers().items():
        if isinstance(raw, dict) and _is_gateway_entry("codex", raw):
            forwarded = {str(v) for v in raw.get("env_vars") or ()} | set(raw.get("env") or {})
            if gaps := sorted(needed - forwarded):
                missing[name] = gaps
    return missing


def _gateway_entry(client: str, command: str, args: list[str], config: Config) -> dict[str, Any]:
    """Client-native entry for the gateway (shapes match what each client's own CLI writes)."""
    settings = config.settings
    # A proxied call may have to start the upstream first, then run the call itself; the client
    # must outwait the slowest server (per-server overrides included).
    budgets = [
        config.effective(spec, "startup_timeout") + config.effective(spec, "call_timeout")
        for spec in config.enabled_servers()
    ]
    tool_timeout = int(max(budgets, default=settings.startup_timeout + settings.call_timeout) + 30)
    match client:
        case "claude":
            return {"type": "stdio", "command": command, "args": args, "env": {}}
        case "vscode":
            return {"type": "stdio", "command": command, "args": args}
        case "gemini":
            return {"command": command, "args": args, "timeout": tool_timeout * 1000}
        case "codex":
            entry: dict[str, Any] = {
                "command": command,
                "args": args,
                "startup_timeout_sec": GATEWAY_STARTUP_TIMEOUT,
                "tool_timeout_sec": tool_timeout,
            }
            if env_vars := forwarded_env_vars(config):
                entry["env_vars"] = env_vars  # codex passes nothing else through
            return entry
        case _:
            return {"command": command, "args": args}


def _merge_entry(current: Any, managed: dict[str, Any]) -> dict[str, Any]:
    """``managed`` keys over the existing entry: keys the user added survive a reinstall.

    A user's ``env`` is kept as is and ``env_vars`` only gains the missing names.
    """
    if not isinstance(current, dict):
        return managed
    merged = {**current, **managed}
    if isinstance(current.get("env"), dict):
        merged["env"] = current["env"]
    if isinstance(current.get("env_vars"), list):
        kept = current["env_vars"]
        merged["env_vars"] = [*kept, *(v for v in managed.get("env_vars", ()) if v not in kept)]
    return merged


# --------------------------------------------------------------------------- import


def read_client_servers(
    client: str, *, scope: str = "user", project_dir: Path | None = None
) -> dict[str, ServerSpec]:
    """Client entries converted to ServerSpecs (entries that can't be converted are left out)."""
    entries = read_client_entries(client, scope=scope, project_dir=project_dir)
    return {name: spec for name, spec in entries.items() if isinstance(spec, ServerSpec)}


def read_client_entries(
    client: str, *, scope: str = "user", project_dir: Path | None = None
) -> dict[str, ServerSpec | str]:
    """Every client entry: its ServerSpec, or why it cannot be moved into the switchboard."""
    target = client_target(client, scope=scope, project_dir=project_dir)
    workspace = _workspace(scope, project_dir)
    entries: dict[str, ServerSpec | str] = {}
    for raw_name, raw in _ClientFile.load(target).servers().items():
        try:
            entries[raw_name] = _entry_to_spec(client, _safe_name(raw_name), raw, workspace)
        except ValueError as exc:
            entries[raw_name] = str(exc)
    return entries


def claude_local_servers() -> dict[str, list[str]]:
    """Claude Code "local"-scope servers (``projects[<path>].mcpServers`` in ~/.claude.json) by project.

    ``claude mcp add`` writes there by default; these are not imported automatically.
    """
    target = client_target("claude")
    if not target.path.exists():
        return {}
    projects = _ClientFile.load(target).doc.get("projects")
    found: dict[str, list[str]] = {}
    for project, settings in projects.items() if isinstance(projects, dict) else ():
        servers = settings.get("mcpServers") if isinstance(settings, dict) else None
        if not isinstance(servers, dict):
            continue
        if names := [name for name, raw in servers.items() if not _is_gateway_entry("claude", raw)]:
            found[project] = names
    return found


def import_servers(
    client: str,
    config_path: Path,
    *,
    names: list[str] | None = None,
    remove_from_client: bool = False,
    scope: str = "user",
    project_dir: Path | None = None,
    dry_run: bool = False,
) -> ImportResult:
    """Copy ``client``'s servers into the switchboard config, optionally removing them there.

    Entries already in the config with an identical launch fingerprint count as imported
    for removal purposes; same name with a different launch is skipped and left alone.
    """
    target = client_target(client, scope=scope, project_dir=project_dir)
    doc = _ClientFile.load(target)
    existing = dict(load_config(config_path).servers)
    result = ImportResult(client, target.path, config_path, dry_run=dry_run)
    entries = doc.servers()
    workspace = _workspace(scope, project_dir)
    to_save: list[ServerSpec] = []
    to_remove: list[str] = []
    for missing in sorted(set(names or ()) - set(entries)):
        result.skipped[missing] = "not found in client config"
    for raw_name, raw in entries.items():
        if names is not None and raw_name not in names:
            continue
        try:
            spec = _entry_to_spec(client, _safe_name(raw_name), raw, workspace)
        except ValueError as exc:
            result.skipped[raw_name] = str(exc)
            continue
        if is_gateway_spec(spec):
            result.skipped[raw_name] = "the switchboard gateway itself"
            continue
        present = existing.get(spec.name)
        if present is None:
            existing[spec.name] = spec
            to_save.append(spec)
            result.imported.append(spec)
        elif present.fingerprint() == spec.fingerprint():
            result.skipped[raw_name] = "already in switchboard config"
        else:
            result.skipped[raw_name] = f"a different server named {spec.name!r} is already configured"
            continue
        to_remove.append(raw_name)
    if remove_from_client:
        result.removed = to_remove
        for raw_name in to_remove:
            doc.delete(raw_name)
    if dry_run:
        return result
    for spec in to_save:
        save_server(config_path, spec)
    if result.removed:
        result.backup = doc.save()
    return result


def _safe_name(name: str) -> str:
    """Coerce a client entry name into a valid switchboard server name."""
    return _NAME_RE.sub("-", name)[:48] or "server"


def _workspace(scope: str, project_dir: Path | None) -> Path | None:
    """The folder an editor's ``${workspaceFolder}`` means for this scope (unknown for user scope)."""
    return (project_dir or Path.cwd()).resolve() if scope == "project" else None


def _is_gateway_entry(client: str, raw: Any) -> bool:
    try:
        return is_gateway_spec(_entry_to_spec(client, "gateway", raw, None))
    except ValueError:
        return False


def _escape(text: str) -> str:
    """A literal string in switchboard syntax (``$`` -> ``$$``)."""
    return text.replace("$", "$$")


def _translate(value: Any, client: str, workspace: Path | None) -> str:
    """A client-native string in switchboard syntax; ValueError when it cannot be expressed.

    The client's own variable references become ``${VAR}`` (Claude: ``${VAR}``,
    ``${VAR:-default}``; Gemini: ``$VAR``, ``${VAR}``; Cursor/VS Code: ``${env:VAR}``, and
    editor variables are resolved where possible). Any other ``$`` is literal and escaped.
    """
    text = str(value)
    if client == "codex":  # codex never expands variables
        return _escape(text)

    def substitute(match: re.Match[str]) -> str:
        body, bare = match.group(1), match.group(2)
        if bare is not None:
            return f"${{{bare}}}" if client == "gemini" else f"$${bare}"
        if body is None:
            return "$$"
        if client in _EDITORS:
            prefix, _, rest = body.partition(":")
            if prefix == "env" and _VAR_NAME_RE.match(rest):
                return f"${{{rest}}}"
            if body in ("workspaceFolder", "workspaceRoot", "workspaceFolderBasename"):
                if workspace is None:
                    raise ValueError(f"uses ${{{body}}}, which only the editor can resolve (try --scope project)")
                return _escape(workspace.name if body == "workspaceFolderBasename" else str(workspace))
            if body == "userHome":
                return _escape(str(Path.home()))
            if body in ("pathSeparator", "/"):
                return os.sep
        name, default_sep, _ = body.partition(":-")
        if _VAR_NAME_RE.match(name) and (not default_sep or client == "claude"):
            return f"${{{body}}}"
        raise ValueError(f"uses ${{{body}}}, which the switchboard cannot resolve")

    return _DOLLAR_RE.sub(substitute, text)


def _entry_to_spec(client: str, name: str, raw: Any, workspace: Path | None) -> ServerSpec:
    """Convert one client-native entry to a ServerSpec; ValueError explains why it can't be."""
    if not isinstance(raw, dict):
        raise ValueError("entry is not a table/object")
    if client == "codex":
        return _codex_entry_to_spec(name, raw)

    def norm(value: Any) -> str:
        return _translate(value, client, workspace)

    kind = raw.get("type")
    if kind not in (None, "stdio", "http", "sse", "streamable-http", "streamableHttp"):
        raise ValueError(f"unsupported transport type {kind!r}")
    command = raw.get("command")
    url = raw.get("httpUrl") or raw.get("url")
    if command:
        transport = "stdio"
    elif url:
        if client == "gemini":
            transport = "http" if "httpUrl" in raw or kind == "http" else "sse"
        else:
            transport = "sse" if kind == "sse" else "http"
    else:
        raise ValueError("no command or url")
    if raw.get("envFile"):
        raise ValueError(
            "uses envFile, which the switchboard does not read; move those variables into env as ${VAR} references"
        )
    if not command:
        if auth_key := next((k for k in _CLIENT_AUTH_KEYS if raw.get(k)), None):
            raise ValueError(f"authenticates through the client ({auth_key}), which the switchboard cannot do")
        if not raw.get("headers"):
            raise ValueError(_OAUTH_REASON)
    timeout_ms = raw.get("timeout") if client == "gemini" else None
    return ServerSpec(
        name=name,
        description=str(raw.get("description", "")),
        transport=transport,
        command=norm(command) if command else None,
        args=tuple(norm(a) for a in raw.get("args") or ()),
        env={str(k): norm(v) for k, v in (raw.get("env") or {}).items()},
        cwd=norm(raw["cwd"]) if raw.get("cwd") else None,
        url=None if command else norm(url),
        headers={str(k): norm(v) for k, v in (raw.get("headers") or {}).items()},
        call_timeout=timeout_ms / 1000 if isinstance(timeout_ms, int | float) else None,
        allow_tools=tuple(raw.get("includeTools") or ("*",)),
        deny_tools=tuple(raw.get("excludeTools") or ()),
    )


def _codex_entry_to_spec(name: str, raw: dict[str, Any]) -> ServerSpec:
    """Codex values are literal (escaped); ``env_vars``/``*_env_var`` names become ``${VAR}``."""
    command = raw.get("command")
    url = raw.get("url")
    if not command and not url:
        raise ValueError("no command or url")
    headers = {str(k): _escape(str(v)) for k, v in (raw.get("http_headers") or {}).items()}
    headers |= {str(k): f"${{{v}}}" for k, v in (raw.get("env_http_headers") or {}).items()}
    if token_var := raw.get("bearer_token_env_var"):
        headers["Authorization"] = f"Bearer ${{{token_var}}}"
    if not command and not headers:
        raise ValueError(_OAUTH_REASON)
    env = {str(k): _escape(str(v)) for k, v in (raw.get("env") or {}).items()}
    for var in raw.get("env_vars") or ():
        if not isinstance(var, str) or not _VAR_NAME_RE.match(var):
            raise ValueError(f"unsupported env_vars entry {var!r}")
        env.setdefault(var, f"${{{var}}}")  # forwarded from the environment, as codex does
    return ServerSpec(
        name=name,
        transport="stdio" if command else "http",
        command=_escape(command) if command else None,
        args=tuple(_escape(str(a)) for a in raw.get("args") or ()),
        env=env,
        cwd=_escape(raw["cwd"]) if raw.get("cwd") else None,
        url=None if command else _escape(url),
        headers=headers,
        startup_timeout=raw.get("startup_timeout_sec"),
        call_timeout=raw.get("tool_timeout_sec"),
        enabled=bool(raw.get("enabled", True)),
        allow_tools=tuple(raw.get("enabled_tools") or ("*",)),
        deny_tools=tuple(raw.get("disabled_tools") or ()),
    )


# --------------------------------------------------------------------------- file handling


class _ClientFile:
    """A client config file loaded for editing: a JSON(C) object, or codex TOML kept as text."""

    def __init__(self, target: ClientTarget, text: str | None) -> None:
        self.target = target
        self.text = text
        self.is_toml = target.client == "codex"
        self.key = "mcp_servers" if self.is_toml else _JSON_KEYS[target.client]
        self.has_comments = False
        self.content = text or ""  # TOML: the current text, edited table by table
        if self.is_toml:
            self.doc: dict[str, Any] = tomllib.loads(self.content)
        else:
            stripped, self.has_comments = _strip_jsonc(self.content)
            self.doc = json.loads(stripped) if stripped.strip() else {}
            if not isinstance(self.doc, dict):
                raise ClientError(f"{target.path}: expected a JSON object at top level")

    @classmethod
    def load(cls, target: ClientTarget) -> _ClientFile:
        text = None
        if target.path.exists():
            with target.path.open(encoding="utf-8-sig", newline="") as fh:  # keep CRLF visible
                text = fh.read()
        try:
            return cls(target, text)
        except (json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ClientError(f"cannot parse {target.path} ({exc}); fix or edit it by hand") from exc

    def servers(self) -> dict[str, Any]:
        """Plain-python copy of the server entries."""
        table = self.doc.get(self.key)
        if table is None:
            return {}
        if not isinstance(table, dict):
            raise ClientError(f"{self.target.path}: {self.key!r} is not a table/object")
        return copy.deepcopy(table)

    def set(self, name: str, entry: dict[str, Any]) -> None:
        self.servers()  # validates the table
        if self.is_toml:
            self._edit_toml(name, entry)
            return
        self._refuse_if_commented(f'add "{name}": {json.dumps(entry)} to "{self.key}"')
        self.doc.setdefault(self.key, {})[name] = entry

    def delete(self, name: str) -> bool:
        if name not in self.servers():
            return False
        if self.is_toml:
            self._edit_toml(name, None)
        else:
            self._refuse_if_commented(f'remove "{name}" from "{self.key}"')
            del self.doc[self.key][name]
        return True

    def _refuse_if_commented(self, change: str) -> None:
        if self.has_comments:
            raise ClientError(
                f"{self.target.path} contains comments, which rewriting it would drop; "
                f"make this change by hand: {change}"
            )

    def _edit_toml(self, name: str, entry: dict[str, Any] | None) -> None:
        """Set or (``entry`` None) delete ``[mcp_servers.<name>]``, verified by re-parsing."""
        expected = copy.deepcopy(self.doc)
        servers = expected.setdefault(self.key, {})
        if entry is None:
            servers.pop(name, None)
        else:
            servers[name] = entry
        for edit in (_toml_text_edit, _toml_document_edit):
            try:
                candidate = edit(self.content, name, entry)
                parsed = tomllib.loads(candidate)
            except (ValueError, tomlkit.exceptions.TOMLKitError):  # TOMLDecodeError is a ValueError
                continue
            if _without_empty_servers(parsed) == _without_empty_servers(expected):
                self.content, self.doc = candidate, parsed
                return
        raise ClientError(
            f"cannot edit [mcp_servers.{name}] in {self.target.path} without changing other entries "
            "(unusual layout, e.g. dotted keys or an inline mcp_servers table); edit it by hand"
        )

    def render(self) -> str:
        if self.is_toml:
            return self.content
        rendered = json.dumps(self.doc, indent=_json_indent(self.text), ensure_ascii=False)
        return rendered + "\n" if self.text is None or self.text.endswith("\n") else rendered

    def save(self) -> Path | None:
        """Back up the original (if any), then write atomically. Returns the backup path."""
        backup = _backup(self.target) if self.text is not None else None
        rendered = self.render()
        if self.text and "\r\n" in self.text and "\r\n" not in rendered:
            rendered = rendered.replace("\n", "\r\n")
        _atomic_write(self.target.path, rendered)
        self.text = rendered
        return backup


# --------------------------------------------------------------------------- JSONC

_JSON_STRING = r'"(?:\\.|[^"\\])*"'
_JSONC_COMMENT_RE = re.compile(rf"{_JSON_STRING}|//[^\n]*|/\*.*?\*/", re.DOTALL)
_JSONC_TRAILING_COMMA_RE = re.compile(rf"{_JSON_STRING}|,(?=\s*[}}\]])")


def _strip_jsonc(text: str) -> tuple[str, bool]:
    """``text`` without // and /* */ comments and trailing commas; also whether it had comments."""
    had_comments = False

    def drop_comment(match: re.Match[str]) -> str:
        nonlocal had_comments
        if match.group(0).startswith('"'):
            return match.group(0)
        had_comments = True
        return " "

    text = _JSONC_COMMENT_RE.sub(drop_comment, text)
    text = _JSONC_TRAILING_COMMA_RE.sub(lambda m: m.group(0) if m.group(0).startswith('"') else "", text)
    return text, had_comments


# --------------------------------------------------------------------------- codex TOML


def _without_empty_servers(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if not (k == "mcp_servers" and v == {})}


def _header_path(line: str) -> tuple[str, ...] | None:
    """Key path of a ``[table]`` / ``[[array]]`` header line, None for any other line."""
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    try:
        node: Any = tomllib.loads(stripped)
    except tomllib.TOMLDecodeError:
        return None
    path: list[str] = []
    while isinstance(node, dict) and len(node) == 1:
        key, node = next(iter(node.items()))
        path.append(key)
    return tuple(path)


def _is_comment(line: str) -> bool:
    return line.lstrip().startswith("#")


def _toml_entry_span(lines: list[str], name: str) -> tuple[int, int, int] | None:
    """Line span of ``[mcp_servers.<name>]`` with its sub-tables, as (first, header, end).

    ``lines[header:end]`` is the table itself; ``lines[first:header]`` a comment block that
    describes it (directly above the header, after a blank line). A comment block directly
    above the next header belongs to that table and is left out.
    """
    target = ("mcp_servers", name)
    header = next((i for i, line in enumerate(lines) if _header_path(line) == target), None)
    if header is None:
        return None
    following = (i for i in range(header + 1, len(lines)) if (p := _header_path(lines[i])) and p[:2] != target)
    end = next(following, None)
    if end is None:
        end = len(lines)  # last table: trailing comments are its own
    else:
        while end > header + 1 and _is_comment(lines[end - 1]):
            end -= 1
    while end > header + 1 and not lines[end - 1].strip():
        end -= 1
    first = header
    while first > 0 and _is_comment(lines[first - 1]):
        first -= 1
    if first == 0 or lines[first - 1].strip():
        first = header  # not a separate block: the file's header comment or the previous table's
    return first, header, end


def _render_toml_entry(name: str, entry: dict[str, Any]) -> list[str]:
    body = tomlkit.document()
    for key, value in entry.items():
        if isinstance(value, dict):
            table = tomlkit.inline_table()
            table.update(value)
            value = table
        body[key] = value
    return [f"[mcp_servers.{tomlkit.key(name).as_string()}]", *tomlkit.dumps(body).splitlines()]


def _toml_text_edit(text: str, name: str, entry: dict[str, Any] | None) -> str:
    """Rewrite only the entry's own lines; a new entry is appended at the end of the file."""
    lines = text.splitlines()
    span = _toml_entry_span(lines, name)
    if span is None and (entry is None or name in (tomllib.loads(text).get("mcp_servers") or {})):
        raise ValueError(f"mcp_servers.{name} is not a [table] of its own")
    if entry is None:
        assert span is not None
        first, _, end = span
        del lines[first:end]
        if 0 < first < len(lines) and not lines[first - 1].strip() and not lines[first].strip():
            del lines[first]  # no double blank line where the entry was
        while first == 0 and lines and not lines[0].strip():
            del lines[0]
    elif span is not None:
        lines[span[1] : span[2]] = _render_toml_entry(name, entry)
    else:
        lines += ([""] if any(line.strip() for line in lines) else []) + _render_toml_entry(name, entry)
    return "\n".join(lines) + "\n" if lines else ""


def _toml_document_edit(text: str, name: str, entry: dict[str, Any] | None) -> str:
    """Fallback through tomlkit, for layouts the text edit does not handle (checked by the caller)."""
    doc = tomlkit.parse(text)
    servers = doc.get("mcp_servers")
    if servers is None:
        servers = tomlkit.table(is_super_table=True)
        doc["mcp_servers"] = servers
    if entry is None:
        del servers[name]
    else:
        servers[name] = entry
    return tomlkit.dumps(doc)


def _json_indent(text: str | None) -> int | str:
    """Indentation used by an existing JSON file (default 2)."""
    match = re.search(r"^[{\[]\s*?\n([ \t]+)\S", text or "")
    if not match:
        return 2
    indent = match.group(1)
    return len(indent) if set(indent) == {" "} else indent


def _backup(target: ClientTarget) -> Path:
    backups = state_home() / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest = backups / f"{target.client}-{stamp}-{target.path.name}"
    shutil.copy2(target.path, dest)
    return dest


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temp file in the same directory + os.replace (retrying Windows share locks).

    A symlinked file (dotfile managers) is written at its target, keeping the link.
    """
    path = path.resolve() if path.is_symlink() else path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        if path.exists():
            shutil.copymode(path, tmp)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)
