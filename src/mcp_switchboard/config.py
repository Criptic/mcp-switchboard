"""Switchboard configuration: TOML loading, validation, env expansion and write-back."""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import json
import os
import re
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, cast

import tomlkit
import tomlkit.exceptions
import tomlkit.items

DEFAULT_HOME: Path = Path.home() / ".mcp-switchboard"

Transport = Literal["stdio", "http", "sse"]
TRANSPORTS: tuple[Transport, ...] = ("stdio", "http", "sse")
EXPOSE_MODES = ("discovery", "activate")
TIMEOUT_FIELDS = ("idle_timeout", "startup_timeout", "call_timeout")
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
_ENV_RE = re.compile(r"\$\$|\$\{([^}]*)\}|\$\{")
_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def state_home() -> Path:
    """State directory: ``$MCP_SWITCHBOARD_HOME`` or ``~/.mcp-switchboard``."""
    override = os.environ.get("MCP_SWITCHBOARD_HOME")
    if override:
        return Path(override).expanduser()
    # Resolved per call (not via DEFAULT_HOME) so a patched HOME/USERPROFILE is honoured.
    return Path.home() / ".mcp-switchboard"


def default_config_path() -> Path:
    """Config file: ``$MCP_SWITCHBOARD_CONFIG`` or ``state_home()/config.toml``."""
    override = os.environ.get("MCP_SWITCHBOARD_CONFIG")
    if override:
        return Path(override).expanduser()
    return state_home() / "config.toml"


class ConfigError(Exception):
    """Invalid or unusable configuration; the message is meant for humans."""


def _did_you_mean(word: str, options: Iterable[str]) -> str:
    match = difflib.get_close_matches(word, list(options), n=1, cutoff=0.6)
    return f" (did you mean {match[0]!r}?)" if match else ""


SECRETS_FILENAME = "secrets.env"


def load_secrets(path: Path | None = None) -> dict[str, str]:
    """``KEY=VALUE`` lines of ``state_home()/secrets.env`` (``#`` comments, blank lines skipped).

    Lets a config reference a secret as ``${VAR}`` without putting it in the config or in the
    environment of every agent app. The process environment wins over this file. A missing or
    unreadable file is simply empty.
    """
    path = path or (state_home() / SECRETS_FILENAME)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, sep, val = line.partition("=")
        name, val = name.strip(), val.strip()
        if not sep or not _VAR_NAME_RE.match(name):
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        values[name] = val
    return values


def expand_env(value: str, env: Mapping[str, str] | None = None) -> str:
    """Expand ``${VAR}`` and ``${VAR:-default}``; ``$$`` is a literal ``$``.

    A ``:-`` default applies when the variable is unset or empty. Raises
    ConfigError for a missing variable without default or malformed syntax.
    """
    source = os.environ if env is None else env

    def substitute(match: re.Match[str]) -> str:
        token = match.group(0)
        if token == "$$":
            return "$"
        body = match.group(1)
        if body is None:
            raise ConfigError(f"unterminated '${{' in {value!r} (write '$$' for a literal '$')")
        name, sep, default = body.partition(":-")
        if not _VAR_NAME_RE.match(name):
            raise ConfigError(f"invalid variable reference '${{{body}}}' in {value!r}")
        current = source.get(name)
        if sep:
            return current if current else default
        if current is None:
            raise ConfigError(f"environment variable {name!r} is not set")
        return current

    return _ENV_RE.sub(substitute, value)


def env_references(value: str) -> set[str]:
    """Variable names referenced as ``${VAR}`` / ``${VAR:-default}`` in ``value``."""
    names = set()
    for match in _ENV_RE.finditer(value):
        name = (match.group(1) or "").partition(":-")[0]
        if _VAR_NAME_RE.match(name):
            names.add(name)
    return names


@dataclass(frozen=True)
class ServerSpec:
    """One upstream MCP server as configured (env references unexpanded)."""

    name: str
    description: str = ""
    tags: tuple[str, ...] = ()
    transport: Transport = "stdio"
    command: str | None = None
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict, hash=False)
    cwd: str | None = None
    url: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict, hash=False)
    idle_timeout: float | None = None
    startup_timeout: float | None = None
    call_timeout: float | None = None
    keep_alive: bool = False
    enabled: bool = True
    allow_tools: tuple[str, ...] = ("*",)
    deny_tools: tuple[str, ...] = ()
    dynamic_tools: bool = False  # tool set changes at runtime: re-list after every call
    validate_arguments: bool = True  # check call_tool arguments against the cached inputSchema first
    read_cache_seconds: float = 0  # reuse results of identical readOnlyHint calls this long (0 = off)
    skill: bool | None = None  # serve a generated skill for this server (None = settings.generate_skills)

    def __post_init__(self) -> None:
        # Normalise sequences/mappings so specs are immutable whatever callers pass in.
        for name in ("tags", "args", "allow_tools", "deny_tools"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        for name in ("env", "headers"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))

    def fingerprint(self) -> str:
        """SHA-256 of the launch-relevant fields; changes invalidate the tool cache."""
        payload = {
            "transport": self.transport,
            "command": self.command,
            "args": list(self.args),
            "env": sorted(self.env.items()),
            "cwd": self.cwd,
            "url": self.url,
            "headers": sorted(self.headers.items()),
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def tool_allowed(self, tool_name: str) -> bool:
        """True if the tool matches an allow glob and no deny glob (case-sensitive)."""
        return any(fnmatchcase(tool_name, p) for p in self.allow_tools) and not any(
            fnmatchcase(tool_name, p) for p in self.deny_tools
        )

    def env_references(self) -> set[str]:
        """Environment variables this server's launch fields reference (see ``resolved``)."""
        fields = [self.command or "", *self.args, *self.env.values(), self.cwd or "", self.url or ""]
        return set().union(*(env_references(v) for v in [*fields, *self.headers.values()]))

    def resolved(self) -> ServerSpec:
        """Copy with ``${VAR}`` references expanded from the current environment."""

        source = {**load_secrets(), **os.environ}

        def expand(value: str, where: str) -> str:
            try:
                return expand_env(value, source)
            except ConfigError as exc:
                raise ConfigError(f"servers.{self.name}.{where}: {exc}") from None

        return dataclasses.replace(
            self,
            command=expand(self.command, "command") if self.command is not None else None,
            args=tuple(expand(a, f"args[{i}]") for i, a in enumerate(self.args)),
            env={k: expand(v, f"env.{k}") for k, v in self.env.items()},
            cwd=expand(self.cwd, "cwd") if self.cwd is not None else None,
            url=expand(self.url, "url") if self.url is not None else None,
            headers={k: expand(v, f"headers.{k}") for k, v in self.headers.items()},
        )


@dataclass(frozen=True)
class Settings:
    """Global defaults from ``[settings]``."""

    idle_timeout: float = 600
    startup_timeout: float = 60
    call_timeout: float = 300
    expose: Literal["discovery", "activate"] = "discovery"
    max_running: int = 8
    events: bool = True  # write the gateway event log (logs/events/)
    event_retention_days: int = 30  # 0 = keep forever
    forward_instructions: bool = True  # append an upstream's usage notes to its first call result
    result_budget_bytes: int = 32768  # spool call results larger than this (0 = never)
    spool_ttl_hours: float = 24
    detach_max: int = 8  # concurrent detached calls per gateway process
    breaker_failures: int = 3  # consecutive failed starts before a server's breaker opens
    breaker_cooldown: float = 30  # seconds the breaker stays open before a half-open retry
    usage_boost: float = 0.5  # search: score x (1 + usage_boost * log1p(call count)), capped at x2
    usage_window_days: int = 30  # 0 = whole event log
    peer_event_dirs: tuple[str, ...] = ()  # other machines' mirrored event dirs (doctor compares builds)
    serve_skills: bool = True  # serve skills (io.modelcontextprotocol/skills) to 2026-07-28 clients
    generate_skills: bool = False  # serve a generated skill://switchboard/<name>/SKILL.md per server
    skill_dirs: tuple[str, ...] = ()  # folders whose <name>/SKILL.md sub-folders are served verbatim


def split_pin(pin: str, servers: Iterable[str]) -> tuple[str, str | None] | None:
    """``"server"`` -> (server, None); ``"server__tool"`` -> (server, tool); None if no server matches.

    A pin equal to a configured server name wins; otherwise the longest configured
    server name followed by ``__`` (same routing rule as native ``<server>__<tool>`` names).
    """
    names = set(servers)
    if pin in names:
        return pin, None
    best = max((n for n in names if pin.startswith(n + "__") and len(pin) > len(n) + 2), key=len, default=None)
    return (best, pin[len(best) + 2 :]) if best is not None else None


@dataclass(frozen=True)
class Config:
    """A parsed, validated configuration."""

    path: Path | None
    settings: Settings
    servers: Mapping[str, ServerSpec]
    profiles: Mapping[str, tuple[str, ...]]
    pins: tuple[str, ...] = ()  # "server" (all its tools) or "server__tool"
    aliases: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    profile_pins: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))

    def for_profile(self, profile: str | None) -> Config:
        """Restrict to a profile's servers (config order kept); None returns self."""
        if profile is None:
            return self
        if profile not in self.profiles:
            known = ", ".join(self.profiles) or "none defined"
            raise ConfigError(
                f"unknown profile {profile!r}{_did_you_mean(profile, self.profiles)}; "
                f"available profiles: {known}"
            )
        wanted = set(self.profiles[profile])
        servers = {n: s for n, s in self.servers.items() if n in wanted}
        pins = self.profile_pins.get(profile, self.pins)
        kept = tuple(p for p in pins if (hit := split_pin(p, self.servers)) and hit[0] in wanted)
        profile_pins = {profile: self.profile_pins[profile]} if profile in self.profile_pins else {}
        return dataclasses.replace(
            self,
            servers=MappingProxyType(servers),
            profiles=MappingProxyType({profile: self.profiles[profile]}),
            pins=kept,
            profile_pins=MappingProxyType(profile_pins),
        )

    def pinned(self) -> list[tuple[str, str | None]]:
        """Pins as (server, tool-or-None), in config order (each pin names a configured server)."""
        return [hit for p in self.pins if (hit := split_pin(p, self.servers)) is not None]

    def enabled_servers(self) -> list[ServerSpec]:
        """Enabled servers in config order."""
        return [s for s in self.servers.values() if s.enabled]

    def effective(self, spec: ServerSpec, field: str) -> float:
        """Per-server timeout override, falling back to the settings value."""
        if field not in TIMEOUT_FIELDS:
            raise ValueError(f"not a timeout field: {field!r}")
        override = getattr(spec, field)
        return float(override if override is not None else getattr(self.settings, field))


# --------------------------------------------------------------------------- parsing

_SETTINGS_KEYS = (
    "idle_timeout", "startup_timeout", "call_timeout", "expose", "max_running",
    "events", "event_retention_days", "forward_instructions", "result_budget_bytes",
    "spool_ttl_hours", "detach_max", "breaker_failures", "breaker_cooldown", "usage_boost",
    "usage_window_days", "peer_event_dirs", "serve_skills", "generate_skills",
    "skill_dirs",
)  # fmt: skip
_SERVER_KEYS = (
    "description", "tags", "transport", "command", "args", "env", "cwd", "url", "headers",
    "idle_timeout", "startup_timeout", "call_timeout", "keep_alive", "enabled",
    "allow_tools", "deny_tools", "dynamic_tools", "validate_arguments", "read_cache_seconds", "skill",
)  # fmt: skip
_PROFILE_KEYS = ("servers", "pin")
_TOP_KEYS = ("pin", "settings", "servers", "profiles", "aliases")
# settings.<key>: (minimum, what) for integer settings
_INT_SETTINGS = {
    "max_running": (1, "an integer >= 1"),
    "event_retention_days": (0, "an integer >= 0 (0 = keep forever)"),
    "result_budget_bytes": (0, "an integer >= 0 (0 = never spool)"),
    "detach_max": (1, "an integer >= 1"),
    "breaker_failures": (1, "an integer >= 1"),
    "usage_window_days": (0, "an integer >= 0 (0 = whole event log)"),
}


def _check_keys(table: Mapping[str, Any], allowed: tuple[str, ...], where: str) -> None:
    for key in table:
        if key not in allowed:
            prefix = f"{where}: " if where else ""
            raise ConfigError(f"{prefix}unknown key {key!r}{_did_you_mean(key, allowed)}")


def _table(value: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{where}: expected a table")
    return value


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{where}: expected a string, got {type(value).__name__}")
    return value


def _str_list(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{where}: expected a list of strings")
    return tuple(value)


def _str_map(value: Any, where: str) -> dict[str, str]:
    """Table of strings; numbers are accepted and stringified (e.g. ``PORT = 8080``)."""
    result: dict[str, str] = {}
    for key, item in _table(value, where).items():
        if isinstance(item, bool) or not isinstance(item, str | int | float):
            raise ConfigError(f"{where}.{key}: expected a string")
        result[str(key)] = str(item)
    return result


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: expected true or false")
    return value


def _number(value: Any, where: str, *, positive: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"{where}: expected a number of seconds")
    if value < 0 or (positive and value == 0):
        raise ConfigError(f"{where}: must be {'> 0' if positive else '>= 0'}")
    return float(value)


def _choice[T: str](value: Any, options: tuple[T, ...], where: str) -> T:
    if value not in options:
        allowed = ", ".join(repr(o) for o in options)
        raise ConfigError(f"{where}: must be one of {allowed}, got {value!r}")
    return cast(T, value)


def _parse_settings(data: Any) -> Settings:
    table = _table(data, "settings")
    _check_keys(table, _SETTINGS_KEYS, "settings")
    kwargs: dict[str, Any] = {}
    for key in TIMEOUT_FIELDS:
        if key in table:
            kwargs[key] = _number(table[key], f"settings.{key}", positive=key != "idle_timeout")
    if "expose" in table:
        kwargs["expose"] = _choice(table["expose"], EXPOSE_MODES, "settings.expose")
    for key, (minimum, what) in _INT_SETTINGS.items():
        if key in table:
            value = table[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ConfigError(f"settings.{key}: expected {what}")
            kwargs[key] = value
    for key in ("events", "forward_instructions", "serve_skills", "generate_skills"):
        if key in table:
            kwargs[key] = _bool(table[key], f"settings.{key}")
    for key in ("spool_ttl_hours", "breaker_cooldown"):
        if key in table:
            kwargs[key] = _number(table[key], f"settings.{key}", positive=True)
    if "usage_boost" in table:
        kwargs["usage_boost"] = _number(table["usage_boost"], "settings.usage_boost", positive=False)
    if "peer_event_dirs" in table:
        kwargs["peer_event_dirs"] = _str_list(table["peer_event_dirs"], "settings.peer_event_dirs")
    if "skill_dirs" in table:
        kwargs["skill_dirs"] = _str_list(table["skill_dirs"], "settings.skill_dirs")
    return Settings(**kwargs)


def _parse_server(name: str, data: Any) -> ServerSpec:
    where = f"servers.{name}"
    if not _NAME_RE.match(name):
        raise ConfigError(f"{where}: invalid server name (use 1-48 letters, digits, '_' or '-')")
    table = _table(data, where)
    _check_keys(table, _SERVER_KEYS, where)

    parsers: dict[str, Callable[[Any, str], Any]] = {
        "description": _str,
        "tags": _str_list,
        "command": _str,
        "args": _str_list,
        "env": _str_map,
        "cwd": _str,
        "url": _str,
        "headers": _str_map,
        "keep_alive": _bool,
        "enabled": _bool,
        "allow_tools": _str_list,
        "deny_tools": _str_list,
        "dynamic_tools": _bool,
        "validate_arguments": _bool,
        "skill": _bool,
    }
    kwargs: dict[str, Any] = {
        key: parse(table[key], f"{where}.{key}") for key, parse in parsers.items() if key in table
    }
    for key in TIMEOUT_FIELDS:
        if key in table:
            kwargs[key] = _number(table[key], f"{where}.{key}", positive=key != "idle_timeout")
    if "read_cache_seconds" in table:
        kwargs["read_cache_seconds"] = _number(table["read_cache_seconds"], f"{where}.read_cache_seconds", positive=False)

    command, url = kwargs.get("command"), kwargs.get("url")
    if command is not None and url is not None:
        raise ConfigError(f"{where}: set either 'command' or 'url', not both")
    if command is None and url is None:
        raise ConfigError(f"{where}: needs either 'command' or 'url'")
    transport: Transport
    if "transport" in table:
        transport = _choice(table["transport"], TRANSPORTS, f"{where}.transport")
        if transport == "stdio" and command is None:
            raise ConfigError(f"{where}: transport 'stdio' needs 'command'")
        if transport != "stdio" and url is None:
            raise ConfigError(f"{where}: transport {transport!r} needs 'url'")
    else:
        transport = "http" if url is not None else "stdio"
    if not command and command is not None:
        raise ConfigError(f"{where}.command: must not be empty")
    if not url and url is not None:
        raise ConfigError(f"{where}.url: must not be empty")
    return ServerSpec(name=name, transport=transport, **kwargs)


def _parse_pins(value: Any, where: str, servers: Mapping[str, ServerSpec]) -> tuple[str, ...]:
    """Validate ``pin`` lists: each entry names a configured server (tool part unchecked)."""
    pins = _str_list(value, where)
    for pin in pins:
        if split_pin(pin, servers) is None:
            server = pin.partition("__")[0]
            raise ConfigError(
                f"{where}: {pin!r} does not name a configured server{_did_you_mean(server, servers)}"
                " (use \"server\" or \"server__tool\")"
            )
    return tuple(dict.fromkeys(pins))


def _parse_aliases(data: Any) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for term, expansion in _table(data, "aliases").items():
        if not str(term).strip():
            raise ConfigError("aliases: empty alias name")
        if not isinstance(expansion, str) or not expansion.strip():
            raise ConfigError(f"aliases.{term}: expected a non-empty string")
        aliases[str(term)] = expansion
    return aliases


def _parse_profiles(
    data: Any, servers: Mapping[str, ServerSpec]
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    profiles: dict[str, tuple[str, ...]] = {}
    pins: dict[str, tuple[str, ...]] = {}
    for name, body in _table(data, "profiles").items():
        where = f"profiles.{name}"
        table = _table(body, where)
        _check_keys(table, _PROFILE_KEYS, where)
        members = _str_list(table.get("servers", []), f"{where}.servers")
        for member in members:
            if member not in servers:
                raise ConfigError(
                    f"{where}.servers: unknown server {member!r}{_did_you_mean(member, servers)}"
                )
        profiles[name] = members
        if "pin" in table:
            pins[name] = _parse_pins(table["pin"], f"{where}.pin", servers)
    return profiles, pins


def parse_config(data: dict, path: Path | None = None) -> Config:
    """Validate a raw TOML mapping; errors name the offending table and key."""
    _check_keys(data, _TOP_KEYS, "")
    settings = _parse_settings(data.get("settings", {}))
    servers = {
        name: _parse_server(name, body)
        for name, body in _table(data.get("servers", {}), "servers").items()
    }
    profiles, profile_pins = _parse_profiles(data.get("profiles", {}), servers)
    return Config(
        path=path,
        settings=settings,
        servers=MappingProxyType(servers),
        profiles=MappingProxyType(profiles),
        pins=_parse_pins(data.get("pin", []), "pin", servers),
        aliases=MappingProxyType(_parse_aliases(data.get("aliases", {}))),
        profile_pins=MappingProxyType(profile_pins),
    )


def load_config(path: Path | None = None) -> Config:
    """Load and validate the config file; a missing file yields an empty Config."""
    path = path if path is not None else default_config_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return parse_config({}, path)
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read config: {exc}") from exc
    try:
        data = tomllib.loads(raw.decode("utf-8-sig"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    try:
        return parse_config(data, path)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from None


# --------------------------------------------------------------------------- writing


def server_to_toml_table(spec: ServerSpec) -> dict:
    """Minimal TOML-ready mapping for ``[servers.<name>]`` (defaults omitted)."""
    defaults = ServerSpec(name=spec.name)
    table: dict[str, Any] = {}
    if spec.description:
        table["description"] = spec.description
    if spec.tags:
        table["tags"] = list(spec.tags)
    if spec.command is not None:
        table["command"] = spec.command
    if spec.args:
        table["args"] = list(spec.args)
    if spec.env:
        table["env"] = dict(spec.env)
    if spec.cwd is not None:
        table["cwd"] = spec.cwd
    if spec.url is not None:
        table["url"] = spec.url
    inferred = "http" if spec.url is not None else "stdio"
    if spec.transport != inferred:
        table["transport"] = spec.transport
    if spec.headers:
        table["headers"] = dict(spec.headers)
    for key in (
        *TIMEOUT_FIELDS, "keep_alive", "enabled", "allow_tools", "deny_tools", "dynamic_tools",
        "validate_arguments", "read_cache_seconds", "skill",
    ):  # fmt: skip
        value = getattr(spec, key)
        if value != getattr(defaults, key):
            table[key] = list(value) if isinstance(value, tuple) else value
    return table


def _read_document(path: Path) -> tomlkit.TOMLDocument:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return tomlkit.document()
    try:
        return tomlkit.parse(text)
    except tomlkit.exceptions.ParseError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc


def _write_document(path: Path, doc: tomlkit.TOMLDocument) -> None:
    """Validate the edited document, then write it atomically (through a symlink, not over it)."""
    try:
        parse_config(doc.unwrap(), path)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    path = path.resolve() if path.is_symlink() else path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(tomlkit.dumps(doc))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _inline(mapping: dict[str, Any]) -> tomlkit.items.InlineTable:
    table = tomlkit.inline_table()
    table.update(mapping)
    return table


def save_server(path: Path, spec: ServerSpec, *, replace: bool = False) -> None:
    """Add (or with ``replace`` overwrite) ``[servers.<name>]``, keeping the rest of the file."""
    doc = _read_document(path)
    servers = doc.get("servers")
    if servers is None:
        servers = tomlkit.table(is_super_table=True)
        doc["servers"] = servers
    elif not isinstance(servers, tomlkit.items.Table):
        raise ConfigError(f"{path}: 'servers' must be a table")
    if spec.name in servers and not replace:
        raise ConfigError(f"server {spec.name!r} already exists in {path}")

    values = {
        key: _inline(value) if isinstance(value, dict) else value
        for key, value in server_to_toml_table(spec).items()
    }

    existing = servers.get(spec.name)
    if isinstance(existing, tomlkit.items.Table):
        # Edit in place: keeps the table's position and the comments attached to it.
        for key in [k for k in existing if k not in values]:
            del existing[key]
        for key, value in values.items():
            existing[key] = value
    else:
        table = tomlkit.table()
        for key, value in values.items():
            table[key] = value
        table.add(tomlkit.nl())
        servers[spec.name] = table
    _write_document(path, doc)


def remove_server(path: Path, name: str) -> bool:
    """Delete ``[servers.<name>]`` (and its profile references); False if absent."""
    if not path.exists():
        return False
    doc = _read_document(path)
    servers = doc.get("servers")
    if not isinstance(servers, tomlkit.items.Table) or name not in servers:
        return False
    names = list(servers)  # resolve pins against every server, before this one is gone
    del servers[name]
    _drop_pins(doc, name, names)
    profiles = doc.get("profiles")
    if isinstance(profiles, tomlkit.items.Table):
        for profile in profiles.values():
            members = profile.get("servers") if isinstance(profile, Mapping) else None
            if isinstance(members, list):
                while name in members:
                    members.remove(name)
            if isinstance(profile, Mapping):
                _drop_pins(profile, name, names)
    _write_document(path, doc)
    return True


def _drop_pins(container: Any, server: str, servers: Iterable[str]) -> None:
    """Remove pins of a deleted server from ``container["pin"]`` (if any).

    Pins resolve like ``split_pin`` against ``servers`` (all names, the deleted one included):
    removing ``a`` keeps ``a__b__tool`` when a server ``a__b`` exists.
    """
    pins = container.get("pin")
    if isinstance(pins, list):
        names = list(servers)
        doomed = [p for p in pins if isinstance(p, str) and (split_pin(p, names) or ("",))[0] == server]
        for pin in doomed:
            pins.remove(pin)


def save_pins(path: Path, pins: Iterable[str]) -> None:
    """Write the top-level ``pin`` list (removed when empty), keeping the rest of the file.

    An existing array is edited in place (stale entries removed, new ones appended), so
    comments next to the entries that stay survive.
    """
    doc = _read_document(path)
    values = list(dict.fromkeys(pins))
    existing = doc.get("pin")
    if not values:
        if "pin" in doc:
            del doc["pin"]
    elif isinstance(existing, tomlkit.items.Array):
        for index in reversed(range(len(existing))):
            item = existing[index]
            if item not in values or existing.index(item) != index:  # stale or duplicate
                del existing[index]
        present = set(existing)
        for value in values:
            if value not in present:
                existing.append(value)
                present.add(value)
    else:
        array = tomlkit.array()
        array.extend(values)
        if len(values) > 3:
            array.multiline(True)
        doc["pin"] = array  # tomlkit places a new top-level key before the first table
    _write_document(path, doc)
