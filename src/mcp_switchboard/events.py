"""Gateway event log: one JSONL file per gateway process, for external monitoring tools.

Layout: ``state_home()/logs/events/<YYYY-MM-DD>/<gw>.jsonl`` (UTC date of each line; ``gw`` is
a uuid4 hex per process). Schema v1 is a public contract (DESIGN.md, "Event log"): change it
only additively, or bump ``v``. Every line is written with a single
unbuffered ``write()``, so a crash never leaves more than the last line partial. Logging never
raises into request handling: a failed write is logged once and the event is dropped.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from io import FileIO
from pathlib import Path
from typing import Any

import mcp_types as types

from . import __version__
from .config import state_home

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
RESULT_META_KEY = "io.mcp-switchboard/call"
CLI_CLIENT: dict[str, str] = {"name": "mcp-switchboard-cli", "version": __version__}
MAX_ERROR_CHARS = 500
MAX_PREVIEW_CHARS = 300
MAX_PREVIEW_STRING = 120
MAX_QUERY_CHARS = 200
_SECRET_WORDS = (
    r"token|secret|pass(?:w|phrase)|pwd|api[_-]?key|access[_-]?key|ssh[_-]?key"
    r"|auth|bearer|jwt|cookie|credential|private"
)
_SECRET_KEY = re.compile(rf"(?i)({_SECRET_WORDS})")
_NAME_KEYS = ("name", "key", "header")  # {"name": "Authorization", "value": "..."} pairs
MIN_SECRET_CHARS = 4  # shorter argument values are not searched for in free text
# Secrets inside free text: a JSON (or Python repr) member or a query parameter named like a
# secret, a bearer token, and well-known token shapes.
_SECRET_TEXT = (
    (re.compile(rf'(?i)("[^"\n]*(?:{_SECRET_WORDS})[^"\n]*"\s*:\s*)"[^"]*("?)'), r'\1"***\2'),
    (re.compile(rf"(?i)('[^'\n]*(?:{_SECRET_WORDS})[^'\n]*'\s*:\s*)'[^']*('?)"), r"\1'***\2"),
    (re.compile(rf"(?i)\b([\w.-]*(?:{_SECRET_WORDS})[\w.-]*=)[^&\s\"',;]+"), r"\1***"),
    (re.compile(r"(?i)\b(bearer)\s+[\w.~+/=-]{6,}"), r"\1 ***"),
    (
        re.compile(
            r"\b(?:sk-[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|xox[abprs]-[\w-]{10,}|AKIA[0-9A-Z]{16}"
            r"|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+)"
        ),
        "***",
    ),
)
_DATE_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def events_dir() -> Path:
    """Root of the event log: ``state_home()/logs/events``."""
    return state_home() / "logs" / "events"


def utc_timestamp(when: datetime | None = None) -> str:
    """UTC ISO-8601 with milliseconds and ``Z``, e.g. ``2026-12-16T17:21:04.123Z``."""
    when = (when or datetime.now(UTC)).astimezone(UTC)
    return when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z"


def parse_timestamp(text: str) -> datetime:
    """Inverse of ``utc_timestamp`` (any ISO-8601 with offset or ``Z``); naive means UTC."""
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def clip(text: str | None, limit: int) -> str | None:
    """``text`` cut to ``limit`` characters (the last one becoming "…")."""
    if text is None or len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


# --------------------------------------------------------------------------- arguments


def call_tool_arguments(args: Mapping[str, Any]) -> object:
    """The inner tool arguments of a ``call_tool`` request, normalized for ``args_digest``.

    ``arguments`` if present (a JSON string is decoded), else the flat extra keys
    (everything except ``server`` and ``tool``), which is ``{}`` when there are none. Like the
    gateway itself, a null or blank ``arguments`` counts as absent, also after decoding (the
    string ``"null"``), so the digest describes what the gateway forwards (monitoring tools
    that link agent logs to events must normalize the same way). A string that does not decode is returned as is.
    """
    inner = args.get("arguments")
    if isinstance(inner, str) and inner.strip():
        try:
            inner = json.loads(inner)
        except ValueError:
            return inner
    if inner is not None and not (isinstance(inner, str) and not inner.strip()):
        return inner
    return {key: value for key, value in args.items() if key not in ("server", "tool", "arguments")}


def _canonical(inner: object) -> str:
    return json.dumps({} if inner is None else inner, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def args_digest(inner: object) -> str:
    """Contract digest of inner tool arguments (documented with test vectors in DESIGN.md); None = ``{}``."""
    return hashlib.sha256(_canonical(inner).encode("utf-8")).hexdigest()[:16]


def _is_secret_pair(value: Mapping[Any, Any]) -> bool:
    """A ``{"name": "Authorization", "value": ...}``-style entry (header lists, env lists)."""
    return "value" in value and any(isinstance(value.get(k), str) and _SECRET_KEY.search(value[k]) for k in _NAME_KEYS)


def scrub_text(text: str, secrets: Collection[str] = ()) -> str:
    """``text`` with the given secret values and secret-looking substrings replaced by ``***``.

    The patterns catch JSON (or Python repr) members and query parameters named like secrets,
    ``Bearer`` tokens and well-known token shapes (``sk-…``, ``ghp_…``, JWTs, AWS key ids).
    """
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "***")
    for pattern, replacement in _SECRET_TEXT:
        text = pattern.sub(replacement, text)
    return text


def secret_values(value: object) -> set[str]:
    """String values (of ``MIN_SECRET_CHARS`` or more) that ``redact`` masks in ``value``."""
    found: set[str] = set()

    def leaves(item: object) -> None:
        if isinstance(item, Mapping):
            for v in item.values():
                leaves(v)
        elif isinstance(item, list | tuple):
            for v in item:
                leaves(v)
        elif isinstance(item, str) and len(item) >= MIN_SECRET_CHARS:
            found.add(item)

    def walk(item: object) -> None:
        if isinstance(item, Mapping):
            for k, v in item.items():
                if _SECRET_KEY.search(str(k)) or (k == "value" and _is_secret_pair(item)):
                    leaves(v)
                else:
                    walk(v)
        elif isinstance(item, list | tuple):
            for v in item:
                walk(v)

    walk(value)
    return found


def redact(value: object, secrets: Collection[str] = ()) -> object:
    """Copy with secrets masked as ``***`` and long strings cut to 120 chars + "…".

    Masked: values of secret-looking keys (recursively), the ``value`` of a name/value pair whose
    name looks like a secret, and in strings ``secrets`` plus secret-looking text (``scrub_text``).
    """
    if isinstance(value, Mapping):
        pair = _is_secret_pair(value)
        return {
            str(k): "***" if _SECRET_KEY.search(str(k)) or (pair and k == "value") else redact(v, secrets)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(v, secrets) for v in value]
    if isinstance(value, str):
        value = scrub_text(value, secrets)
        return value[:MAX_PREVIEW_STRING] + "…" if len(value) > MAX_PREVIEW_STRING else value
    return value


def args_preview(inner: object) -> str:
    """Redacted compact JSON of the arguments, at most 300 characters.

    Arguments that are a bare string (``arguments`` that is not valid JSON, or double-encoded)
    cannot be redacted reliably and are only described by their length.
    """
    if isinstance(inner, str):
        return f"<unparsed arguments, {len(inner)} chars>"
    redacted = redact({} if inner is None else inner, secret_values(inner))  # a token also quoted elsewhere
    text = json.dumps(redacted, ensure_ascii=False, separators=(",", ":"), default=str)
    return clip(text, MAX_PREVIEW_CHARS) or ""


# --------------------------------------------------------------------------- calls


@dataclass
class CallTrace:
    """One proxied tool call, from the client's request to its ``call`` event."""

    server: str | None
    tool: str | None
    mode: str  # "call_tool" | "native"
    inner: object  # the inner arguments as the client sent them
    call_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started: str = field(default_factory=utc_timestamp)
    _t0: float = field(default_factory=time.perf_counter, repr=False)

    def duration_ms(self) -> int:
        return round((time.perf_counter() - self._t0) * 1000)

    def result_meta(self, *, duration_ms: int, cold_start: bool) -> dict[str, Any]:
        """The ``_meta["io.mcp-switchboard/call"]`` entry for the call's result."""
        return {
            "call_id": self.call_id,
            "server": self.server,
            "tool": self.tool,
            "duration_ms": duration_ms,
            "cold_start": cold_start,
        }


def with_call_meta(result: types.CallToolResult, entry: Mapping[str, Any]) -> types.CallToolResult:
    """``result`` with the switchboard entry merged into (never replacing) its ``_meta``."""
    return result.model_copy(update={"meta": {**(result.meta or {}), RESULT_META_KEY: dict(entry)}})


def _content_types(result: types.CallToolResult) -> list[str]:
    return list(dict.fromkeys(block.type for block in result.content))


def _first_text(result: types.CallToolResult) -> str | None:
    return next((b.text for b in result.content if isinstance(b, types.TextContent)), None)


# --------------------------------------------------------------------------- the writer


class EventLog:
    """Appends schema-v1 events for one process; ``directory=None`` makes every method a no-op.

    ``client`` is the MCP client's ``{"name", "version"}`` (set once it is known).
    """

    def __init__(
        self,
        directory: Path | None,
        *,
        profile: str | None = None,
        client: Mapping[str, Any] | None = None,
        gw: str | None = None,
    ) -> None:
        self.directory = directory
        self.gw = gw or uuid.uuid4().hex
        self.pid = os.getpid()
        self.profile = profile
        self.client: dict[str, Any] | None = dict(client) if client else None
        self._lock = threading.Lock()
        self._file: FileIO | None = None
        self._day: str | None = None
        self._warned = False

    @classmethod
    def disabled(cls) -> EventLog:
        return cls(None)

    @property
    def enabled(self) -> bool:
        return self.directory is not None

    @property
    def path(self) -> Path | None:
        """The file currently written to (None before the first event)."""
        if self.directory is None or self._day is None:
            return None
        return self.directory / self._day / f"{self.gw}.jsonl"

    def set_client(self, name: str, version: str | None) -> None:
        self.client = {"name": name, "version": version}

    def emit(self, event: str, **fields: Any) -> None:
        """Append one event; never raises."""
        if self.directory is None:
            return
        try:
            now = datetime.now(UTC)
            record = {
                "v": SCHEMA_VERSION,
                "ts": utc_timestamp(now),
                "event": event,
                "gw": self.gw,
                "pid": self.pid,
                "client": self.client,
                "profile": self.profile,
                **fields,
            }
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
            with self._lock:
                self._open(now.date().isoformat()).write(line.encode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - logging must never fail the request it describes
            self._warn(f"could not write {event!r} to the event log", exc)

    def record_call(
        self,
        trace: CallTrace,
        *,
        duration_ms: int,
        cold_start: bool,
        startup_ms: int | None,
        result: types.CallToolResult | None,
        error_kind: str | None,
        error: str | None,
        detached: bool = False,
        spooled: bool = False,
        result_pages: int | None = None,
        cached: bool = False,
    ) -> None:
        """Emit the ``call`` event of a finished call (``result`` is what the upstream returned,
        or what the read cache returned for it when ``cached``).

        ``result_pages`` defaults to 1 with a result and 0 without (a spooled result has more).
        """
        if self.directory is None:
            return
        try:
            is_error = error_kind is not None or bool(result and result.is_error)
            if result is not None and result.is_error and error_kind is None:
                error_kind, error = "upstream_error", _first_text(result)
            if error is not None:  # upstreams echo bad input (tokens included) in their error texts
                error = scrub_text(error, secret_values(trace.inner))
            fields = {
                "call_id": trace.call_id,
                "server": trace.server,
                "tool": trace.tool,
                "mode": trace.mode,
                "args_digest": args_digest(trace.inner),
                "args_bytes": len(_canonical(trace.inner).encode("utf-8")),
                "args_preview": args_preview(trace.inner),
                "started": trace.started,
                "duration_ms": duration_ms,
                "cold_start": cold_start,
                "startup_ms": startup_ms,
                "is_error": is_error,
                "error_kind": error_kind,
                "error": clip(error, MAX_ERROR_CHARS),
                "result_bytes": len(result.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8"))
                if result
                else 0,
                "content_types": _content_types(result) if result else [],
                "detached": detached,
                "spooled": spooled,
                "result_pages": result_pages if result_pages is not None else (1 if result else 0),
                "cached": cached,
            }
        except Exception as exc:  # noqa: BLE001 - see emit
            self._warn("could not describe a call for the event log", exc)
            return
        self.emit("call", **fields)

    def close(self) -> None:
        with self._lock:
            if self._file is not None:
                try:
                    self._file.close()
                except OSError:
                    pass
            self._file = None

    def _open(self, day: str) -> FileIO:
        """The file for ``day``; a process crossing midnight (UTC) moves on to the new date's folder."""
        if self._file is None or day != self._day:
            if self._file is not None:
                self._file.close()
                self._file = None
            assert self.directory is not None
            folder = self.directory / day
            folder.mkdir(parents=True, exist_ok=True)
            self._file = FileIO(folder / f"{self.gw}.jsonl", "ab")  # unbuffered: one write() per line
            self._day = day
        return self._file

    def _warn(self, message: str, exc: Exception) -> None:
        if self._warned:
            logger.debug(message, exc_info=exc)
        else:
            self._warned = True
            logger.warning("%s (further failures are logged at debug level)", message, exc_info=exc)


def cleanup_events(directory: Path, retention_days: int, *, today: date | None = None) -> list[str]:
    """Delete date folders older than ``retention_days`` (0 keeps everything); returns their names."""
    if retention_days <= 0 or not directory.is_dir():
        return []
    cutoff = (today or datetime.now(UTC).date()) - timedelta(days=retention_days)
    removed = []
    for child in sorted(directory.iterdir()):
        if not (child.is_dir() and _DATE_DIR.match(child.name)):
            continue
        try:
            day = date.fromisoformat(child.name)
        except ValueError:
            continue
        if day < cutoff:
            shutil.rmtree(child, ignore_errors=True)
            removed.append(child.name)
    return removed


# --------------------------------------------------------------------------- reading (CLI)


class EventReader:
    """Reads events incrementally from every file under the events folder (for ``events --follow``)."""

    def __init__(self, directory: Path, *, since: datetime | None = None, server: str | None = None) -> None:
        self.directory = directory
        self.since = since
        self.server = server
        self._offsets: dict[Path, int] = {}

    def poll(self) -> list[dict[str, Any]]:
        """Events appended since the last poll, oldest first (a partial last line waits for the next poll)."""
        events: list[tuple[datetime, dict[str, Any]]] = []
        for path in self._files():
            start = self._offsets.get(path, 0)
            try:
                with path.open("rb") as fh:
                    fh.seek(start)
                    data = fh.read()
            except OSError:
                continue
            complete = data[: data.rfind(b"\n") + 1]
            self._offsets[path] = start + len(complete)
            for raw in complete.splitlines():
                if (item := self._parse(raw)) is not None:
                    events.append(item)
        events.sort(key=lambda item: item[0])
        return [event for _, event in events]

    def _files(self) -> list[Path]:
        if not self.directory.is_dir():
            return []
        first_day = self.since.astimezone(UTC).date().isoformat() if self.since else ""
        days = [d for d in self.directory.iterdir() if d.is_dir() and _DATE_DIR.match(d.name) and d.name >= first_day]
        return [f for day in sorted(days) for f in sorted(day.glob("*.jsonl"))]

    def _parse(self, raw: bytes) -> tuple[datetime, dict[str, Any]] | None:
        try:
            event = json.loads(raw)
            when = parse_timestamp(event["ts"])
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        if not isinstance(event, dict):
            return None
        if self.since is not None and when < self.since:
            return None
        if self.server is not None and event.get("server") != self.server:
            return None
        return when, event


def _seconds(ms: object) -> str:
    return f"{ms / 1000:.1f}s" if isinstance(ms, int | float) else "?"


def format_event(event: Mapping[str, Any]) -> str:
    """One compact human-readable line (local time)."""
    try:
        when = parse_timestamp(str(event.get("ts"))).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        when = str(event.get("ts"))
    client = (event.get("client") or {}).get("name") or "-"
    kind = str(event.get("event"))
    server = event.get("server")
    detail: str
    match kind:
        case "call":
            detail = f"{server}.{event.get('tool')} {_seconds(event.get('duration_ms'))}"
            if event.get("mode") == "native":
                detail += " (native)"
            if event.get("detached"):
                detail += " (detached)"
            if event.get("cached"):
                detail += " (cached)"
            if event.get("spooled"):
                detail += f" spooled {event.get('result_pages')} pages"
            if event.get("cold_start"):
                detail += f" cold start {_seconds(event.get('startup_ms'))}"
            if event.get("is_error"):
                first_line = str(event.get("error") or "").splitlines()[0:1]
                detail += f" ERROR {event.get('error_kind')}" + (f": {first_line[0][:120]}" if first_line else "")
            detail += f"  args {event.get('args_preview')}"
        case "meta":
            detail = str(event.get("tool"))
            if server:
                detail += f" {server}"
            if event.get("query"):
                detail += f" {event['query']!r}"
            detail += f" -> {event.get('result_count')} {_seconds(event.get('duration_ms'))}"
            if event.get("confidence"):
                detail += f" {event['confidence']}" + (f" top {event['top']}" if event.get("top") else "")
            if event.get("is_error"):
                detail += " ERROR"
        case "upstream_start":
            detail = (
                f"{server} started for {event.get('reason')} in {_seconds(event.get('startup_ms'))}, "
                f"{event.get('tool_count')} tools"
            )
        case "upstream_start_failed":
            error = str(event.get("error") or "").splitlines()[0:1]
            detail = f"{server} FAILED after {_seconds(event.get('startup_ms'))}: {error[0][:160] if error else '?'}"
        case "upstream_stop":
            detail = f"{server} stopped ({event.get('reason')}) after {event.get('uptime_s')}s, {event.get('calls')} calls"
        case "tools_changed":
            changes = [f"+{n}" for n in event.get("added") or []] + [f"-{n}" for n in event.get("removed") or []]
            detail = f"{server} {' '.join(changes) or '(no change)'} -> {event.get('tool_count')} tools"
        case "gateway_start":
            servers = event.get("servers") or []
            profile = f" profile {event['profile']}" if event.get("profile") else ""
            build = f" build {event['build']}" if event.get("build") else ""
            detail = f"v{event.get('version')}{build} {event.get('expose')}{profile}, {len(servers)} servers"
            if isinstance(tokens := event.get("schema_tokens"), dict):
                detail += f", schema tokens {tokens.get('lazy')} lazy / {tokens.get('eager')} eager"
        case "result_fetch":
            detail = f"{server}.{event.get('tool')} {event.get('call_id')} page {event.get('page')}"
            detail += f": {event.get('status')}"
        case "breaker_open":
            error = str(event.get("error") or "").splitlines()[0:1]
            detail = (
                f"{server} after {event.get('failures')} failed starts, retry in {event.get('cooldown_s')}s"
                + (f": {error[0][:160]}" if error else "")
            )
        case "breaker_close":
            detail = f"{server} started again"
        case "elicitation":
            detail = f"{server}.{event.get('tool')} -> {event.get('action')}"
        case "skills_list":
            sources = event.get("sources") or {}
            detail = f"{event.get('skill_count')}/{event.get('total')} skills page {event.get('page')}"
            if sources:
                detail += " (" + ", ".join(f"{k} {v}" for k, v in sorted(sources.items())) + ")"
        case "skill_get" | "skill_read":
            detail = f"{event.get('uri')}"
            if server:
                detail = f"{server} {detail}"
            if event.get("cold_start"):
                detail += " (cold start)"
            if event.get("live"):
                detail += " (live)"
            if event.get("is_error"):
                detail += f" ERROR {event.get('error') or ''}".rstrip()
            elif event.get("bytes") is not None:
                detail += f" {event.get('bytes')} bytes {_seconds(event.get('duration_ms'))}"
        case "skills_indexed":
            detail = f"{server} {event.get('skill_count')} skills: {', '.join(event.get('skills') or [])}"
        case "gateway_stop":
            detail = f"after {event.get('uptime_s')}s, {event.get('calls')} calls"
            if event.get("reason"):
                detail += f" ({event['reason']})"
        case "config_reload":
            if event.get("ok") is False:
                error = str(event.get("error") or "").splitlines()[0:1]
                detail = "FAILED, previous config kept" + (f": {error[0][:160]}" if error else "")
            else:
                parts = [
                    f"{label} {', '.join(event.get(key) or [])}"
                    for key, label in (("added", "+"), ("removed", "-"), ("changed", "~"))
                    if event.get(key)
                ]
                if event.get("settings_changed"):
                    parts.append("settings")
                detail = "applied: " + ("; ".join(parts) or "no server changes")
        case _:
            detail = json.dumps({k: v for k, v in event.items() if k not in ("v", "ts", "event", "gw", "pid")})
    return f"{when}  {client:<18} {kind:<21} {detail}"
