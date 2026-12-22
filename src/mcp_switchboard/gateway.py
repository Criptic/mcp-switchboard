"""The switchboard MCP server: a few meta-tools in front of lazily started upstream servers.

Discovery mode exposes ``list_servers``, ``search_tools``, ``describe_tools`` and
``call_tool``. Activate mode adds ``activate_server``/``deactivate_server``, which put an
upstream's tools into the tool list natively as ``<server>__<tool>`` and announce the
change with ``notifications/tools/list_changed`` (on the 2026-07-28 protocol via
``subscriptions/listen``).

Every meta-tool use and proxied call is written to the event log (see ``events``); proxied
results carry ``_meta["io.mcp-switchboard/call"]``, the first successful call to a server
gets its usage notes (upstream instructions) appended once, and a call after which the
server's tool set changed gets a short note saying so.

v0.3: pinned tools are listed natively in both modes (from the cache only); results over
``result_budget_bytes`` are spooled to disk and fetched page by page with ``get_result``, which
also collects ``call_tool(..., detach=true)`` results; ``list_resources`` / ``read_resource`` /
``get_prompt`` reach upstream resources and prompts; upstream elicitation requests are relayed
to the client when it supports them.

v0.4 (usage audit): describe_tools leaves outputSchema out unless asked; the config file is
re-read when it changes (servers added/removed/changed without restarting the gateway);
call_tool arguments are checked against the cached inputSchema before an upstream is started;
"did you mean" suggestions rank by shared words and synonyms; identical calls of read-only
tools can be answered from a short per-server cache, and repeated polling gets a hint about a
server's ``wait*`` tool.
"""

from __future__ import annotations

import atexit
import base64
import contextvars
import functools
import json
import logging
import math
import os
import signal
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import anyio
import anyio.from_thread
import anyio.lowlevel
import anyio.to_thread
import mcp_types as types
from anyio.streams.memory import MemoryObjectSendStream
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.session import ServerSession
from mcp.server.stdio import stdio_server
from mcp.server.subscriptions import (
    InMemorySubscriptionBus,
    ListenHandler,
    ToolsListChanged,
)
from mcp.shared.dispatcher import ProgressFnT
from mcp.shared.exceptions import MCPError
from mcp.shared.message import ServerMessageMetadata
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from . import __version__
from .buildinfo import build_id
from .catalog import Catalog, ServerCatalog, ToolEntry, search_confidence
from .config import Config, ConfigError, ServerSpec, load_config, state_home
from .events import (
    MAX_ERROR_CHARS,
    MAX_QUERY_CHARS,
    RESULT_META_KEY,
    CallTrace,
    EventLog,
    args_digest,
    call_tool_arguments,
    cleanup_events,
    clip,
    events_dir,
    scrub_text,
    secret_values,
    with_call_meta,
)
from .skills import (
    CACHE_SCOPE,
    EXTENSION as SKILLS_EXTENSION,
    SKILL_TTL_MS,
    Generated,
    LocalFile,
    LocalSkills,
    SkillIndex,
    Source,
    Upstream,
    build_index,
    digest,
    entry_for_upstream,
    gateway_uri,
    skill_count,
    upstream_skills,
)
from .spool import (
    PageRangeError,
    Spool,
    min_size,
    result_size,
    spool_notice,
    with_page_footer,
)
from .suggest import did_you_mean, similarity
from .upstream import UpstreamError, UpstreamManager, track_launches
from .validation import check_arguments, invalid_arguments_message

logger = logging.getLogger(__name__)

SERVER_NAME = "switchboard"
NATIVE_SEPARATOR = "__"
INSTRUCTIONS_BUDGET = 2500
DIRECTORY_NAMES_BUDGET = 400
TOOL_DIRECTORY_BUDGET = 700
DEFAULT_SEARCH_LIMIT = 8
MAX_SEARCH_LIMIT = 50
PARENT_POLL_INTERVAL = 2.0
STDIN_CHUNK = 65536
ERROR_PREFIX = "switchboard: "
NOTES_SHOWN = "(shown earlier in this session; describe_tools(server, notes=true) repeats them)"
SPOOL_PURGE_INTERVAL = 3600.0
SCHEMA_HITS_AMBIGUOUS = 3
JOB_PURGE_INTERVAL = 60.0  # seconds between sweeps of finished detached calls
FINISHED_JOBS_PER_SLOT = 4  # finished detached calls kept: this many per detach_max slot
READ_CACHE_MAX_ENTRIES = 128  # cached read-only results per gateway process
READ_CACHE_MAX_BYTES = 256 * 1024  # larger results are not cached
POLL_WINDOW = 120.0  # seconds: the same read-only call this often within the window is polling
POLL_HINT_CALLS = 5
POLL_KEYS_MAX = 512
SKILLS_PAGE_SIZE = 50  # skills/list entries per page

_READ_ONLY = types.ToolAnnotations(read_only_hint=True)
_SERVER_ARG = {"server": {"type": "string", "description": "Server name, e.g. from list_servers or search_tools."}}

ToolHandler = Callable[[dict[str, Any]], Awaitable[tuple[types.CallToolResult, int]]]  # result, result_count


class _ToolError(Exception):
    """A meta-tool failure reported to the model as an ``isError`` result; ``kind`` is for the event log."""

    def __init__(self, message: str, kind: str = "bad_arguments") -> None:
        super().__init__(message)
        self.kind = kind


# --------------------------------------------------------------------------- results


def _json_result(payload: object) -> types.CallToolResult:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return types.CallToolResult(content=[types.TextContent(text=text)])


def _error_result(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=ERROR_PREFIX + message)], is_error=True)


def _did_you_mean(name: str, options: list[str]) -> str:
    return did_you_mean(name, options)  # word overlap + synonyms + spelling, see suggest.py


# Extra fields for the ``meta`` event of the meta-tool call running in this task.
_META_EXTRA: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("switchboard_meta", default=None)


def _truncate(text: str, max_len: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= max_len else text[: max(max_len - 1, 0)].rstrip() + "…"


def _names_line(specs: list[ServerSpec]) -> str:
    """Comma-separated server names, cut to a small budget, for tool descriptions."""
    if not specs:
        return "Servers: none configured."
    return f"Servers: {_truncate(', '.join(s.name for s in specs), DIRECTORY_NAMES_BUDGET)}."


def _brief_directory(specs: list[ServerSpec]) -> str:
    """Server names with short descriptions, for clients that drop the initialize instructions."""
    for desc_len in (60, 40, 25):
        parts = [f"{s.name} ({_truncate(s.description, desc_len)})" if s.description else s.name for s in specs]
        text = f"Servers: {'; '.join(parts)}."
        if len(text) <= TOOL_DIRECTORY_BUDGET:
            return text
    return _names_line(specs)


# --------------------------------------------------------------------------- instructions


def _directory_line(spec: ServerSpec, catalog: Catalog, desc_len: int) -> str:
    line = f"- {spec.name}"
    if desc_len and spec.description:
        line += f": {_truncate(spec.description, desc_len)}"
    if spec.tags:
        line += f" [{', '.join(spec.tags)}]"
    cached = catalog.get(spec.name)
    if cached is not None and catalog.is_fresh(spec):
        count = sum(1 for t in cached.tools if spec.tool_allowed(t.name))
        notes = ", has usage notes" if cached.instructions else ""
        if spec.dynamic_tools:
            notes += ", tools change at runtime"
        if _has_extras(cached):
            notes += ", has resources/prompts"
        return f"{line} ({count} tools{notes})"
    return f"{line} (not indexed yet)"


def _extras(cached: ServerCatalog | None) -> tuple[list[dict[str, Any]] | None, ...]:
    """(resources, resource_templates, prompts) of a cached server; None = not offered / unknown."""
    if cached is None:
        return None, None, None
    return cached.resources, cached.resource_templates, cached.prompts


def _has_extras(cached: ServerCatalog | None) -> bool:
    return any(_extras(cached))


def build_instructions(config: Config, catalog: Catalog) -> str:
    """Initialize-time instructions: a compact server directory plus how to use the meta-tools."""
    specs = config.enabled_servers()
    if not specs:
        return (
            "Switchboard: no upstream MCP servers are configured yet. "
            "Add some with `mcp-switchboard add` or `mcp-switchboard import`."
        )
    header = "Switchboard gives on-demand access to these MCP servers (each starts only when used):"
    usage = [
        "Use them whenever a task involves one of these services or capabilities:",
        (
            '1. search_tools("what you need") finds the right server and tool; '
            "describe_tools(server) lists all tools of one server."
        ),
        "2. describe_tools(server, tools=[...]) returns the exact argument schemas.",
        "3. call_tool(server, tool, arguments) runs the tool. list_servers shows status and errors.",
        (
            "4. Big results come back in pages: get_result(call_id, page). "
            "For long jobs call_tool(..., detach=true) returns a call_id at once; poll get_result(call_id)."
        ),
    ]
    if any((c := catalog.get(s.name)) is not None and c.instructions and catalog.is_fresh(s) for s in specs):
        usage.append(
            "Servers marked 'has usage notes' have rules from their authors (e.g. what to ask the user first): "
            "read them with describe_tools(server) before their first call_tool."
        )
    if any(_has_extras(catalog.get(s.name)) and catalog.is_fresh(s) for s in specs):
        usage.append(
            "list_resources(server) shows a server's resources and prompts; "
            "read_resource(server, uri) and get_prompt(server, prompt) fetch them."
        )
    if config.settings.expose == "activate":
        usage.append("For many calls to one server, activate_server(server) adds its tools as <server>__<tool>.")
    footer = "\n".join(usage)
    for desc_len in (160, 100, 60, 30, 0):
        directory = "\n".join(_directory_line(s, catalog, desc_len) for s in specs)
        text = f"{header}\n{directory}\n{footer}"
        if len(text) <= INSTRUCTIONS_BUDGET:
            return text
    budget = INSTRUCTIONS_BUDGET - len(header) - len(footer) - 80  # room for the "… more" line
    lines: list[str] = []
    used = 0
    for index, spec in enumerate(specs):
        line = _directory_line(spec, catalog, 0)
        if used + len(line) > budget:
            lines.append(f"- … and {len(specs) - index} more (call list_servers)")
            break
        lines.append(line)
        used += len(line) + 1
    return f"{header}\n" + "\n".join(lines) + f"\n{footer}"


# --------------------------------------------------------------------------- argument helpers


def _optional_str(args: dict[str, Any], key: str) -> str | None:
    value = args.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _ToolError(f"Argument {key!r} must be a string.")
    return value


def _required_str(args: dict[str, Any], key: str) -> str:
    value = _optional_str(args, key)
    if value is None:
        raise _ToolError(f"Missing required argument {key!r}.")
    return value


def _arguments_arg(value: object) -> dict[str, Any] | None:
    """The ``arguments`` object of call_tool; a JSON-encoded object string is accepted too."""
    if isinstance(value, str) and value.strip():
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise _ToolError("Argument 'arguments' must be a JSON object.") from None
    if value is None or (isinstance(value, str) and not value.strip()):
        return None  # absent (a blank string too), as in events.call_tool_arguments
    if not isinstance(value, dict):
        raise _ToolError("Argument 'arguments' must be a JSON object.")
    return value


def _progress_requested(meta: Mapping[str, Any] | None) -> bool:
    """Whether the client's request carries ``_meta.progressToken``."""
    if not meta:
        return False
    return meta.get("progress_token") is not None or meta.get("progressToken") is not None


def _tool_detail(entry: ToolEntry, *, with_output_schema: bool = False) -> dict[str, Any]:
    """A tool as describe_tools shows it; the (often large) outputSchema only on request."""
    detail: dict[str, Any] = {"name": entry.name}
    if entry.title:
        detail["title"] = entry.title
    detail["description"] = entry.description
    detail["inputSchema"] = entry.input_schema
    if entry.output_schema:
        if with_output_schema:
            detail["outputSchema"] = entry.output_schema
        else:
            detail["has_output_schema"] = True
    if entry.annotations:
        detail["annotations"] = entry.annotations
    return detail


def _read_only(entry: ToolEntry | None) -> bool:
    return entry is not None and bool((entry.annotations or {}).get("readOnlyHint") is True)


def _config_signature(path: Path | None) -> tuple[int, int] | None:
    """(mtime_ns, size) of the config file; None when it is missing or unreadable."""
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _served_uri(source: Upstream, returned: str, *, requested: str) -> str:
    """Gateway URI of content an upstream returned: always inside that upstream's own namespace, whatever
    URI it claims."""
    return requested if returned == source.uri else gateway_uri(source.server, returned) or requested


def _digest_differs(index: SkillIndex, item: types.TextResourceContents | types.BlobResourceContents) -> bool:
    """The bytes read are not the ones the served skill entry lists."""
    if (listed := index.digests.get(item.uri)) is None:
        return False
    try:
        text = isinstance(item, types.TextResourceContents)
        data = item.text.encode("utf-8") if text else base64.b64decode(item.blob)
    except ValueError:  # malformed base64
        return True
    return digest(data) != listed


def _native_tool(name: str, entry: ToolEntry) -> types.Tool:
    """An upstream tool as listed natively (as ``name``) in activate mode."""
    annotations = types.ToolAnnotations.model_validate(entry.annotations) if entry.annotations else None
    return types.Tool(
        name=name,
        title=entry.title,
        description=f"[{entry.server}] {entry.description}".rstrip(),
        input_schema={**(entry.input_schema or {}), "type": "object"},
        output_schema=entry.output_schema if (entry.output_schema or {}).get("type") == "object" else None,
        annotations=annotations,
    )


# --------------------------------------------------------------------------- the gateway


class _GetSkillParams(types.RequestParams):
    """``skills/get`` params (io.modelcontextprotocol/skills)."""

    uri: str


class _GatewayServer(Server[Any]):
    """Lowlevel ``Server`` whose default init options advertise ``tools.listChanged`` when it can change.

    Skills (and the ``resources`` capability their files need) are advertised only to 2026-07-28+
    connections (``server/discover``): the handshake-era capabilities stay exactly as before, so
    clients without skills support see no change.
    """

    def __init__(
        self, *args: Any, tools_changed: bool, skills_enabled: Callable[[], bool], **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._tools_changed = tools_changed
        self._skills_enabled = skills_enabled

    def get_capabilities(
        self,
        notification_options: NotificationOptions | None = None,
        experimental_capabilities: dict[str, dict[str, Any]] | None = None,
        extensions: dict[str, dict[str, Any]] | None = None,
        *,
        protocol_version: str | None = None,
    ) -> types.ServerCapabilities:
        caps = super().get_capabilities(
            notification_options, experimental_capabilities, extensions, protocol_version=protocol_version
        )
        if protocol_version in MODERN_PROTOCOL_VERSIONS and self._skills_enabled():
            return caps.model_copy(
                update={
                    "resources": types.ResourcesCapability(),  # read-only: no subscribe / listChanged
                    "extensions": {**(caps.extensions or {}), SKILLS_EXTENSION: {}},
                }
            )
        return caps.model_copy(update={"resources": None})  # the resource handlers serve skills only

    def create_initialization_options(
        self,
        notification_options: NotificationOptions | None = None,
        experimental_capabilities: dict[str, dict[str, Any]] | None = None,
        extensions: dict[str, dict[str, Any]] | None = None,
    ) -> InitializationOptions:
        options = notification_options or NotificationOptions(tools_changed=self._tools_changed)
        return super().create_initialization_options(options, experimental_capabilities, extensions)


@dataclass
class _Origin:
    """The client request a proxied call came from (for relaying elicitation requests)."""

    tool: str | None
    session: ServerSession | None
    request_id: types.RequestId | None  # None for detached calls: the request has been answered
    deadline: float | None = None  # anyio clock: when the call's call_timeout runs out
    ended: bool = False  # the call has returned: relayed elicitations are moot
    relays: set[anyio.CancelScope] = field(default_factory=set)  # elicitations relayed for this call

    def end(self) -> None:
        """Mark the call finished and cancel elicitations still waiting for the client."""
        self.ended = True
        for scope in list(self.relays):
            scope.cancel()


@dataclass(eq=False)
class _Job:
    """A detached call and, once finished, its status and result.

    A result that was not spooled is dropped once fetched (the status stays); finished jobs
    are forgotten after the spool TTL or when more than the cap have accumulated.
    """

    call_id: str
    server: str | None
    tool: str | None
    started: float = field(default_factory=time.perf_counter)
    finished: float | None = None
    result: types.CallToolResult | None = None  # what get_result returns (unless spooled or fetched)
    is_error: bool = False
    fetched: bool = False  # the (unspooled) result was delivered and dropped
    notes: list[types.TextContent] = field(default_factory=list)  # appended to page 1 of a spooled result
    spooled: bool = False

    @property
    def status(self) -> str:
        if self.finished is None:
            return "pending"
        return "failed" if self.is_error else "done"


def _can_send_requests(session: ServerSession, *, request_scoped: bool = True) -> bool:
    """Whether server->client requests (elicitation) can reach this client.

    The 2026-07-28 protocol has no back-channel for server-initiated requests. On the
    handshake protocols a request-scoped send needs the (still open) request's channel to
    carry one; a send on the connection's standalone channel (detached calls, whose request
    was answered long ago) does not depend on it.
    """
    if session.protocol_version in MODERN_PROTOCOL_VERSIONS:
        return False
    return bool(getattr(session, "can_send_request", True)) if request_scoped else True


class Gateway:
    """Meta-tool handlers bound to one config, upstream manager and catalog."""

    def __init__(
        self,
        config: Config,
        manager: UpstreamManager,
        catalog: Catalog,
        *,
        events: EventLog | None = None,
        watch_config: bool = False,
        profile: str | None = None,
    ) -> None:
        """``watch_config``: re-read ``config.path`` when it changes (``profile`` is applied to it)."""
        self._config = config
        self._manager = manager
        self._catalog = catalog
        self._events = events if events is not None else EventLog.disabled()
        self._specs = {spec.name: spec for spec in config.enabled_servers()}
        self._activate_mode = config.settings.expose == "activate"
        self._active: dict[str, None] = {}  # insertion-ordered set of activated servers
        self._notes_delivered: set[str] = set()  # servers whose usage notes this session has seen
        self.calls = 0  # proxied calls so far
        self._session: ServerSession | None = None  # latest client session, for change notifications
        self._bus = InMemorySubscriptionBus()
        settings = config.settings
        self._spool = Spool(ttl_hours=settings.spool_ttl_hours)
        self._jobs: dict[str, _Job] = {}  # detached calls of this process
        self._janitor_running = False  # a background sweep of finished jobs is scheduled
        self._origins: dict[str, list[_Origin]] = {}  # server -> calls in flight (latest last)
        self._read_cache: OrderedDict[tuple[str, str, str], tuple[float, types.CallToolResult]] = OrderedDict()
        self._polls: OrderedDict[tuple[str, str, str], deque[float]] = OrderedDict()  # read-only call times
        self._poll_hinted: dict[tuple[str, str, str], float] = {}
        self._watch_config = watch_config and config.path is not None
        self._profile = profile
        self._config_sig = _config_signature(config.path) if self._watch_config else None
        self._config_error: str | None = None  # why the last reload failed (the running config stays)
        self._reload_lock = anyio.Lock()
        self._local_skills = LocalSkills()
        self.skills_page_size = SKILLS_PAGE_SIZE
        manager.elicitation_handler = self._relay_elicitation
        self._meta_tools, self._handlers = self._define_meta_tools()
        # Discovery mode's tool list never changes: pins resolve once, against the cache at startup.
        self._pins_frozen = None if self._activate_mode else self._resolve_pins(log=True)
        if self._activate_mode:
            self._resolve_pins(log=True)
        self.server = _GatewayServer(
            SERVER_NAME,
            version=__version__,
            title="MCP Switchboard",
            instructions=build_instructions(config, catalog),
            on_list_tools=self._on_list_tools,
            on_call_tool=self._on_call_tool,
            on_subscriptions_listen=ListenHandler(self._bus) if self._activate_mode else None,
            on_list_resources=self._on_list_resources,
            on_list_resource_templates=self._on_list_resource_templates,
            on_read_resource=self._on_read_resource,
            tools_changed=self._activate_mode,
            skills_enabled=lambda: self._config.settings.serve_skills,
        )
        self.server.add_request_handler("skills/list", types.PaginatedRequestParams, self._on_skills_list)
        self.server.add_request_handler("skills/get", _GetSkillParams, self._on_skills_get)

    async def upstream_tools_changed(self, server: str) -> None:
        """``UpstreamManager.on_tools_changed`` hook: re-announce the list if ``server`` is active or pinned."""
        if server in self._active or (self._activate_mode and server in self._pinned_servers()):
            await self._announce_tools_changed()

    # ------------------------------------------------------------------ protocol handlers

    async def _on_list_tools(
        self, ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        self._session = ctx.session
        self._note_client(ctx.session)
        await self.check_config()
        native = [_native_tool(name, entry) for name, entry in self._native_tools().items()]
        return types.ListToolsResult(tools=[*self._meta_tools, *native])

    async def _on_call_tool(
        self, ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        self._session = ctx.session
        self._note_client(ctx.session)
        await self.check_config()
        name, args = params.name, params.arguments or {}
        progress = ctx.session.report_progress if _progress_requested(ctx.meta) else None
        if name == "call_tool":
            detach = args.get("detach") is True
            if isinstance(args.get("detach"), bool):  # a call_tool option, not a tool argument
                args = {k: v for k, v in args.items() if k != "detach"}
            trace = CallTrace(_str_or_none(args, "server"), _str_or_none(args, "tool"), "call_tool", None)
            try:
                trace.inner = call_tool_arguments(args)
            except Exception:  # never let bookkeeping fail a call
                logger.debug("could not normalize call_tool arguments", exc_info=True)
            target = functools.partial(_call_tool_target, args)
            if detach:
                return await self._detach(trace, target, ctx.session)
            return await self._call(trace, target, progress, origin=_Origin(trace.tool, ctx.session, ctx.request_id))
        if name == "get_result":
            return await self._get_result(args)
        if (handler := self._handlers.get(name)) is not None:
            return await self._run_meta(name, handler, args)
        native = self._native_tools()
        entry = native.get(name)
        target_name = (entry.server, entry.name) if entry is not None else self._split_native(name)
        if target_name is not None:
            server, tool = target_name
            trace = CallTrace(server, tool, "native", params.arguments)
            origin = _Origin(tool, ctx.session, ctx.request_id)
            return await self._call(trace, lambda: (server, tool, params.arguments), progress, origin=origin)
        options = [t.name for t in self._meta_tools] + list(native)
        return _error_result(
            f"Unknown tool {name!r}.{_did_you_mean(name, options)} "
            "Upstream tools are run with call_tool(server, tool, arguments)."
        )

    # ------------------------------------------------------------------ skills (io.modelcontextprotocol/skills)

    def _skill_index(self) -> SkillIndex:
        """Everything served as skills right now: from config, catalog and skill_dirs (never starts upstreams)."""
        return build_index(self._config, self._catalog, self._local_skills)

    async def _skills_request(self, ctx: ServerRequestContext[Any]) -> None:
        """Preamble of every skill/resource handler: "method not found" where they are not advertised
        (handshake-era connections, ``serve_skills = false``), as in versions without skills."""
        self._note_client(ctx.session)
        await self.check_config()
        if ctx.protocol_version not in MODERN_PROTOCOL_VERSIONS or not self._config.settings.serve_skills:
            raise MCPError(code=types.METHOD_NOT_FOUND, message="Method not found")

    async def _on_skills_list(
        self, ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams
    ) -> dict[str, Any]:
        await self._skills_request(ctx)
        started = time.perf_counter()
        index = await anyio.to_thread.run_sync(self._skill_index)  # local dirs: file I/O
        entries = index.entries
        cursor = params.cursor
        try:
            offset = int(cursor) if cursor else 0
            if offset < 0 or offset > len(entries):
                raise ValueError
        except ValueError:
            raise MCPError(code=types.INVALID_PARAMS, message=f"Invalid cursor: {cursor!r}") from None
        end = offset + self.skills_page_size
        result: dict[str, Any] = {
            "resultType": "complete",
            "skills": entries[offset:end],
            "ttlMs": SKILL_TTL_MS,
            "cacheScope": CACHE_SCOPE,
        }
        if end < len(entries):
            result["nextCursor"] = str(end)
        self._events.emit(
            "skills_list",
            skill_count=len(result["skills"]),
            total=len(entries),
            page=offset // self.skills_page_size + 1,
            sources=index.counts(),
            upstreams=sorted({r.server for r in index.records if r.source == "upstream" and r.server}),
            duration_ms=round((time.perf_counter() - started) * 1000),
        )
        self._manager.refresh_stale_skills()  # for the next listing; this one never waits for an upstream
        return result

    async def _on_skills_get(self, ctx: ServerRequestContext[Any], params: _GetSkillParams) -> dict[str, Any]:
        await self._skills_request(ctx)
        index = await anyio.to_thread.run_sync(self._skill_index)
        record = index.skill(params.uri)
        entry, live = (record.entry if record is not None else None), False
        if record is not None and record.source == "upstream" and record.server and record.upstream_uri:
            try:
                fresh = await self._manager.get_skill_if_running(record.server, record.upstream_uri)
            except UpstreamError:  # the upstream dropped it
                entry = None
            else:
                if fresh is not None and (rewritten := entry_for_upstream(record.server, fresh)) is not None:
                    entry, live = rewritten, True
        if record is None or entry is None:
            server = record.server if record is not None else None
            source = record.source if record is not None else None
            self._events.emit(
                "skill_get", server=server, uri=clip(params.uri, MAX_QUERY_CHARS), source=source, is_error=True
            )
            raise MCPError(code=types.INVALID_PARAMS, message=f"Unknown skill: {params.uri}")
        self._events.emit(
            "skill_get", server=record.server, uri=params.uri, source=record.source, live=live, is_error=False
        )
        return {"resultType": "complete", "skill": entry, "ttlMs": SKILL_TTL_MS, "cacheScope": CACHE_SCOPE}

    async def _on_list_resources(
        self, ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        """The SKILL.md of every served skill (the only resources the gateway itself serves)."""
        await self._skills_request(ctx)
        index = await anyio.to_thread.run_sync(self._skill_index)
        resources = [
            types.Resource(
                uri=entry["uri"],
                name=entry["frontmatter"]["name"],
                description=entry["frontmatter"]["description"],
                mime_type="text/markdown",
            )
            for entry in index.entries
        ]
        return types.ListResourcesResult(resources=resources, ttl_ms=SKILL_TTL_MS, cache_scope=CACHE_SCOPE)

    async def _on_list_resource_templates(
        self, ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListResourceTemplatesResult:
        await self._skills_request(ctx)
        return types.ListResourceTemplatesResult(resource_templates=[], ttl_ms=SKILL_TTL_MS, cache_scope=CACHE_SCOPE)

    async def _on_read_resource(
        self, ctx: ServerRequestContext[Any], params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        await self._skills_request(ctx)
        uri = str(params.uri)
        index = await anyio.to_thread.run_sync(self._skill_index)
        source = index.resolve(uri)
        if source is None:
            self._events.emit("skill_read", server=None, uri=clip(uri, MAX_QUERY_CHARS), source=None, via="resources/read",
                              is_error=True, error="unknown resource")  # fmt: skip
            raise MCPError(code=types.INVALID_PARAMS, message=f"Unknown resource: {uri}")
        contents = await self._read_skill_file(index, uri, source, via="resources/read")
        return types.ReadResourceResult(contents=contents, ttl_ms=SKILL_TTL_MS, cache_scope=CACHE_SCOPE)

    async def _read_skill_file(
        self, index: SkillIndex, uri: str, source: Source, *, via: str
    ) -> list[types.TextResourceContents | types.BlobResourceContents]:
        """Bytes of one served skill file; an upstream's file starts that upstream (lazily). Emits ``skill_read``."""
        started = time.perf_counter()
        server = source.server if isinstance(source, Upstream) else None
        kind = "upstream" if server else ("synthesized" if isinstance(source, Generated) else "local")
        cold = server is not None and self._manager.status(server) != "running"
        fields: dict[str, Any] = {"server": server, "uri": uri, "source": kind, "via": via}
        if server:
            fields["upstream_uri"] = source.uri  # type: ignore[union-attr]
            fields["cold_start"] = cold
        try:
            if isinstance(source, Upstream):
                try:
                    read = await self._manager.read_resource(source.server, source.uri, reason="skill")
                except UpstreamError as exc:
                    code = types.INVALID_PARAMS if exc.kind == "rejected" else types.INTERNAL_ERROR
                    raise MCPError(code=code, message=str(exc)) from None
                contents = [
                    item.model_copy(update={"uri": _served_uri(source, item.uri, requested=uri)})
                    for item in read.contents
                ]
                if any(_digest_differs(index, item) for item in contents):
                    # Changed since it was listed: the host now asks skills/get or skills/list for the new digest.
                    await self._manager.refresh_skills(source.server)
            else:
                if isinstance(source, Generated):
                    data, mime = source.data, source.mime
                else:
                    assert isinstance(source, LocalFile)
                    try:
                        data = await anyio.to_thread.run_sync(source.path.read_bytes)
                    except OSError as exc:  # its text names the local path: that stays in the log
                        logger.warning("cannot read skill file %s: %s", uri, exc)
                        raise MCPError(code=types.INTERNAL_ERROR, message=f"Cannot read {uri}") from None
                    mime = source.mime
                try:
                    contents = [types.TextResourceContents(uri=uri, mime_type=mime, text=data.decode("utf-8"))]
                except UnicodeDecodeError:
                    blob = base64.b64encode(data).decode("ascii")
                    contents = [types.BlobResourceContents(uri=uri, mime_type=mime, blob=blob)]
        except MCPError as exc:
            self._events.emit("skill_read", **fields, duration_ms=round((time.perf_counter() - started) * 1000),
                              is_error=True, error=clip(scrub_text(exc.error.message), MAX_ERROR_CHARS))  # fmt: skip
            raise
        size = sum(len(c.text.encode("utf-8")) if isinstance(c, types.TextResourceContents) else len(c.blob) * 3 // 4
                   for c in contents)  # fmt: skip
        self._events.emit("skill_read", **fields, bytes=size, duration_ms=round((time.perf_counter() - started) * 1000),
                          is_error=False)  # fmt: skip
        return contents

    def _note_client(self, session: ServerSession) -> None:
        """Record the client's name/version (from its initialize request) for the event log."""
        params = session.client_params
        info = params.client_info if params is not None else None
        if info is not None and self._events.client != {"name": info.name, "version": info.version}:
            self._events.set_client(info.name, info.version)
        capabilities = session.client_capabilities
        if capabilities is not None and capabilities.elicitation is not None and _can_send_requests(session):
            self._manager.advertise_elicitation = True  # upstreams started from now on may elicit

    async def _run_meta(self, name: str, handler: ToolHandler, args: dict[str, Any]) -> types.CallToolResult:
        """Run a meta-tool, turning failures into error results, and log a ``meta`` event."""
        started = time.perf_counter()
        count = 0
        extra: dict[str, Any] = {}
        token = _META_EXTRA.set(extra)
        try:
            result, count = await handler(args)
        except (_ToolError, UpstreamError) as exc:
            result = _error_result(str(exc))
        except Exception as exc:
            logger.exception("tool %s failed", name)
            result = _error_result(f"failed to handle {name!r}: {type(exc).__name__}: {exc}")
        finally:
            _META_EXTRA.reset(token)
        query = _str_or_none(args, "query") if name == "search_tools" else None
        self._events.emit(
            "meta",
            tool=name,
            server=_str_or_none(args, "server"),
            query=clip(query, MAX_QUERY_CHARS),
            result_count=count,
            duration_ms=round((time.perf_counter() - started) * 1000),
            is_error=result.is_error,
            **extra,
        )
        return result

    async def _call(
        self,
        trace: CallTrace,
        target: Callable[[], tuple[str, str, dict[str, Any] | None]],
        progress: ProgressFnT | None,
        *,
        origin: _Origin | None = None,
        job: _Job | None = None,
    ) -> types.CallToolResult:
        """Run one proxied call: forward it, annotate the result and log the ``call`` event.

        ``target`` resolves (server, tool, arguments) and may raise ``_ToolError`` for bad input.
        Upstream results are passed through unchanged apart from ``_meta`` and appended notes;
        a result over the budget is spooled and replaced by a notice with a preview. ``job`` is
        the detached call this runs for (its spooled flag and notes are recorded there).
        """
        self.calls += 1
        result: types.CallToolResult | None = None
        error_kind: str | None = None
        error = ""
        before: list[str] = []
        cache_age: float | None = None  # set when the result came from the read cache
        poll_key: tuple[str, str, str] | None = None
        with track_launches() as launches:
            try:
                server, tool, arguments = target()
                trace.server, trace.tool = server, tool
                before = await self._prepare_call(server, tool, arguments)
                entry = self._catalog.find_tool(server, tool)
                if _read_only(entry):
                    poll_key = (server, tool, args_digest(arguments or {}))
                    if (hit := self._cached_result(poll_key)) is not None:
                        cache_age, result = hit
                if result is None:
                    with self._in_flight(server, origin):
                        result = await self._manager.call_tool(server, tool, arguments, progress_callback=progress)
                    if poll_key is not None:
                        self._cache_result(poll_key, result)
            except (_ToolError, UpstreamError) as exc:
                error_kind, error = exc.kind, str(exc)
            except Exception as exc:
                logger.exception("call of %s.%s failed", trace.server, trace.tool)
                error_kind, error = "upstream_error", f"failed to call {trace.tool!r}: {type(exc).__name__}: {exc}"
        duration_ms = trace.duration_ms()
        launch = next((item for item in launches if item.server == trace.server), None)
        cold_start = launch is not None
        meta = trace.result_meta(duration_ms=duration_ms, cold_start=cold_start)
        if cache_age is not None:
            meta["cached"] = True
            meta["cache_age_s"] = round(cache_age, 1)
        final, pages = (result, None) if result is None else await self._spool_if_large(trace, result)
        if pages is not None:
            meta["spooled"] = True
            if job is not None:
                job.spooled = True
        self._events.record_call(
            trace,
            duration_ms=duration_ms,
            cold_start=cold_start,
            startup_ms=launch.startup_ms if launch else None,
            result=result,
            error_kind=error_kind,
            error=error or None,
            detached=job is not None,
            spooled=pages is not None,
            result_pages=pages,
            cached=cache_age is not None,
        )
        if result is None or final is None:
            return with_call_meta(_error_result(error), meta)
        assert trace.server is not None
        notes: list[types.TextContent] = []
        try:
            if cache_age is None:  # a cached answer changed nothing upstream
                notes = await self._notes_after_call(trace.server, before, result)
            if poll_key is not None and not result.is_error and (hint := self._poll_hint(poll_key)):
                notes.append(hint)
        except Exception:  # the upstream's answer matters more than the notes
            logger.exception("could not add notes to the result of %s.%s", trace.server, trace.tool)
        if notes:
            final = final.model_copy(update={"content": [*final.content, *notes]})
            if job is not None:
                job.notes = notes
        return with_call_meta(final, meta)

    async def _spool_if_large(
        self, trace: CallTrace, result: types.CallToolResult
    ) -> tuple[types.CallToolResult, int | None]:
        """(what to return, page count if spooled): over-budget results go to the spool.

        A natively called tool that declares an outputSchema keeps its structuredContent inline
        (clients reject a result without it); only its unstructured content is measured and, if
        still over budget, spooled. Error results are scrubbed of secrets before they are written.
        Paging and file IO run on a worker thread. A result that cannot be spooled (disk error)
        is returned whole.
        """
        budget = self._config.settings.result_budget_bytes
        if budget <= 0:
            return result, None
        keep_structured = result.structured_content is not None and self._declares_output(trace)
        body = result.model_copy(update={"structured_content": None}) if keep_structured else result
        if min_size(body) <= budget and result_size(body) <= budget:  # the common, small case stays on the loop
            return result, None
        secrets = secret_values(trace.inner) if body.is_error else set()

        def spool() -> tuple[int, int, str] | None:
            size = result_size(body)
            if size <= budget:
                return None
            stored = body
            if body.is_error:
                stored = body.model_copy(
                    update={
                        "content": [
                            b.model_copy(update={"text": scrub_text(b.text, secrets)})
                            if isinstance(b, types.TextContent)
                            else b
                            for b in body.content
                        ]
                    }
                )
            pages = self._spool.write(trace.call_id, trace.server, trace.tool, stored, budget=budget)
            return size, pages, spool_notice(trace.call_id, size, pages, stored)

        try:
            spooled = await anyio.to_thread.run_sync(spool)
        except Exception:
            logger.exception("could not spool the result of %s.%s; returning it whole", trace.server, trace.tool)
            return result, None
        if spooled is None:
            return result, None
        _size, pages, notice = spooled
        final = types.CallToolResult(
            content=[types.TextContent(text=notice)],
            structured_content=result.structured_content if keep_structured else None,
            is_error=result.is_error,
            _meta=result.meta,
        )
        return final, pages

    def _declares_output(self, trace: CallTrace) -> bool:
        """Whether ``trace`` is a native call of a tool listed with an outputSchema (see ``_native_tool``)."""
        if trace.mode != "native" or trace.server is None or trace.tool is None:
            return False
        entry = self._catalog.find_tool(trace.server, trace.tool)
        return entry is not None and _native_tool(trace.tool, entry).output_schema is not None

    @contextmanager
    def _in_flight(self, server: str, origin: _Origin | None) -> Iterator[None]:
        """Register a call's client request while it runs, so elicitation can be routed to it.

        The origin's deadline is the server's call_timeout from now; when the call ends, any
        elicitation still waiting for the client on its behalf is cancelled.
        """
        if origin is None:
            yield
            return
        spec = self._specs.get(server)
        timeout = self._config.effective(spec, "call_timeout") if spec is not None else None
        if timeout:
            origin.deadline = anyio.current_time() + float(timeout)
        origins = self._origins.setdefault(server, [])
        origins.append(origin)
        try:
            yield
        finally:
            origins.remove(origin)
            origin.end()

    async def _detach(
        self,
        trace: CallTrace,
        target: Callable[[], tuple[str, str, dict[str, Any] | None]],
        session: ServerSession,
    ) -> types.CallToolResult:
        """Start a call in the background and answer ``{"call_id", "status": "accepted"}`` right away."""
        try:
            server, _tool, _arguments = target()
            self._spec(server)
        except _ToolError:
            return await self._call(trace, target, None)  # reports (and logs) the bad request as usual
        self._purge_jobs()
        pending = sum(1 for job in self._jobs.values() if job.status == "pending")
        if pending >= self._config.settings.detach_max:
            return _error_result(
                f"too many detached calls ({pending} running, limit {self._config.settings.detach_max}). "
                "Wait for one with get_result(call_id), or call without detach."
            )
        job = _Job(trace.call_id, trace.server, trace.tool)
        self._jobs[job.call_id] = job

        async def run() -> None:
            try:
                origin = _Origin(trace.tool, session, None)
                job.result = await self._call(trace, target, None, origin=origin, job=job)
                job.is_error = bool(job.result.is_error)
            except BaseException:
                job.result = _error_result(f"the detached call {trace.call_id} was interrupted.")
                job.is_error = True
                raise
            finally:
                job.finished = time.perf_counter()
                self._purge_jobs()

        self._manager.start_background(run, name=f"switchboard-detached-{job.call_id}")
        self._start_job_janitor()
        return _json_result({"call_id": job.call_id, "status": "accepted"})

    def _start_job_janitor(self) -> None:
        """Sweep finished detached calls periodically while there are any (see ``_purge_jobs``)."""
        if self._janitor_running:
            return
        self._janitor_running = True

        async def sweep() -> None:
            try:
                while self._jobs:
                    await anyio.sleep(JOB_PURGE_INTERVAL)
                    self._purge_jobs()
            finally:
                self._janitor_running = False

        self._manager.start_background(sweep, name="switchboard-detached-janitor")

    def _purge_jobs(self) -> None:
        """Forget finished detached calls older than the spool TTL, and the oldest finished ones
        beyond ``FINISHED_JOBS_PER_SLOT * detach_max``."""
        ttl = self._config.settings.spool_ttl_hours * 3600
        now = time.perf_counter()
        finished = sorted(
            (job for job in self._jobs.values() if job.finished is not None), key=lambda job: job.finished or 0.0
        )
        keep = FINISHED_JOBS_PER_SLOT * max(self._config.settings.detach_max, 1)
        for index, job in enumerate(finished):
            expired = ttl > 0 and job.finished is not None and now - job.finished > ttl
            if expired or index < len(finished) - keep:
                self._jobs.pop(job.call_id, None)

    async def _get_result(self, args: dict[str, Any]) -> types.CallToolResult:
        """``get_result``: a detached call's status or result, or one page of a spooled result."""
        call_id = _str_or_none(args, "call_id")
        page = args.get("page", 1)
        server = tool = None
        status = "unknown"
        try:
            if call_id is None:
                raise _ToolError("Missing required argument 'call_id'.")
            if page is None:
                page = 1
            if not isinstance(page, int) or isinstance(page, bool) or page < 1:
                raise _ToolError("Argument 'page' must be a positive integer.")
            self._purge_jobs()
            job = self._jobs.get(call_id)
            if job is not None:
                server, tool, status = job.server, job.tool, job.status
            if job is not None and job.finished is None:
                elapsed = round(time.perf_counter() - job.started, 1)
                result = _json_result(
                    {"call_id": call_id, "status": "pending", "server": server, "tool": tool, "elapsed_s": elapsed}
                )
            elif job is not None and not job.spooled:
                if page != 1:
                    raise _ToolError(f"Call {call_id} has a single page.")
                if job.result is None:  # delivered before: only the status is kept
                    result = _json_result(
                        {
                            "call_id": call_id,
                            "status": status,
                            "server": server,
                            "tool": tool,
                            "note": "The result was already returned by an earlier get_result.",
                        }
                    )
                else:
                    result, job.result, job.fetched = job.result, None, True
            else:
                try:
                    spooled = await anyio.to_thread.run_sync(self._spool.read_page, call_id, page)
                except PageRangeError as exc:
                    raise _ToolError(f"{exc} for call {call_id}.") from None
                if spooled is None:
                    status = "unknown"
                    hours = f"{self._config.settings.spool_ttl_hours:g}"
                    result = _json_result(
                        {
                            "call_id": call_id,
                            "status": "unknown",
                            "hint": "Unknown or expired call_id: results are kept "
                            f"{hours}h, by the switchboard process that ran the call.",
                        }
                    )
                else:
                    server, tool = spooled.server, spooled.tool
                    status = "failed" if spooled.is_error else "done"
                    blocks = with_page_footer(spooled.blocks, page, spooled.pages)
                    if page == 1 and job is not None:
                        blocks += job.notes
                    entry = {"call_id": call_id, "status": status, "page": page, "pages": spooled.pages}
                    result = types.CallToolResult(
                        content=blocks, is_error=spooled.is_error, _meta={RESULT_META_KEY: entry}
                    )
        except _ToolError as exc:
            result = _error_result(str(exc))
        self._events.emit("result_fetch", call_id=call_id, server=server, tool=tool, page=page, status=status)
        return result

    async def _relay_elicitation(
        self, server: str, params: types.ElicitRequestParams
    ) -> types.ElicitResult | types.ErrorData:
        """Forward an upstream's ``elicitation/create`` to the client (tied to the call that caused it).

        Bounded by what is left of the originating call's call_timeout and cancelled when that
        call ends; either way the upstream gets ``action: "cancel"``.
        """
        origins = self._origins.get(server) or []
        origin = origins[-1] if origins else None
        tool = origin.tool if origin is not None else None
        session = origin.session if origin is not None and origin.session is not None else self._session
        related = origin.request_id if origin is not None else None
        capable = session is not None and _can_send_requests(session, request_scoped=related is not None)
        if not self._manager.advertise_elicitation or session is None or not capable:
            self._events.emit("elicitation", server=server, tool=tool, action="unsupported")
            return types.ErrorData(code=types.INVALID_REQUEST, message="Elicitation not supported by the client")
        if origin is not None and origin.deadline is not None:
            deadline = origin.deadline
        else:
            spec = self._specs.get(server)
            timeout = self._config.effective(spec, "call_timeout") if spec is not None else 0
            deadline = anyio.current_time() + timeout if timeout else math.inf
        answer: types.ElicitResult | None = None
        with anyio.CancelScope(deadline=deadline) as scope:
            if origin is not None:
                if origin.ended:
                    scope.cancel()
                origin.relays.add(scope)
            try:
                answer = await session.send_request(
                    types.ElicitRequest(params=params),
                    types.ElicitResult,
                    metadata=ServerMessageMetadata(related_request_id=related) if related is not None else None,
                )
            except Exception as exc:
                logger.info("relaying an elicitation from %s failed", server, exc_info=True)
                self._events.emit("elicitation", server=server, tool=tool, action="cancel")
                return types.ErrorData(
                    code=types.INTERNAL_ERROR, message=f"{ERROR_PREFIX}the client did not answer: {exc}"
                )
            finally:
                if origin is not None:
                    origin.relays.discard(scope)
        if answer is None:  # timed out, or the call it belongs to ended
            logger.info("elicitation from %s cancelled: the call ended or call_timeout ran out", server)
            self._events.emit("elicitation", server=server, tool=tool, action="cancel")
            return types.ElicitResult(action="cancel")
        self._events.emit("elicitation", server=server, tool=tool, action=answer.action)
        return answer

    # ------------------------------------------------------------------ meta-tools

    def _define_meta_tools(self) -> tuple[list[types.Tool], dict[str, ToolHandler]]:
        names = _names_line(list(self._specs.values()))
        tools = [
            types.Tool(
                name="list_servers",
                description=(
                    "List the MCP servers behind this switchboard: description, tags, status "
                    f"(stopped/running/failed), tool count and last error. {names}"
                ),
                input_schema={"type": "object", "properties": {}},
                annotations=_READ_ONLY,
            ),
            types.Tool(
                name="search_tools",
                description=(
                    "Find upstream tools by what you want to do (e.g. 'create pull request', 'query database'). "
                    "Use it whenever you need a capability you don't have, then describe_tools / call_tool. "
                    f"{_brief_directory(list(self._specs.values()))}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Keywords describing the task."},
                        "server": {"type": "string", "description": "Only search this server."},
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_SEARCH_LIMIT,
                            "default": DEFAULT_SEARCH_LIMIT,
                        },
                        "with_schema": {
                            "type": "boolean",
                            "description": "Include the input schema of the best hit(s), to call_tool right away.",
                        },
                        "with_output_schema": {
                            "type": "boolean",
                            "description": "With with_schema: also include the output schema (usually not needed).",
                        },
                    },
                    "required": ["query"],
                },
                annotations=_READ_ONLY,
            ),
            types.Tool(
                name="describe_tools",
                description=(
                    "Show a server's tools. Without `tools`: every tool name with a one-line summary. "
                    "With `tools`: their full input schemas - read these before call_tool. "
                    "Also returns the server's usage notes (once per session). "
                    "Output schemas are left out unless with_output_schema=true."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        **_SERVER_ARG,
                        "tools": {"type": "array", "items": {"type": "string"}, "description": "Tool names."},
                        "notes": {
                            "type": "boolean",
                            "description": "Repeat the server's usage notes even if already shown in this session.",
                        },
                        "with_output_schema": {
                            "type": "boolean",
                            "description": "Also return the tools' output schemas (can be large).",
                        },
                    },
                    "required": ["server"],
                },
                annotations=_READ_ONLY,
            ),
            types.Tool(
                name="call_tool",
                description=(
                    "Run a tool on an upstream server (started automatically) and return its result. "
                    "Find `server`/`tool` with search_tools and the `arguments` schema with describe_tools; "
                    "put the tool's arguments inside `arguments`."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        **_SERVER_ARG,
                        "tool": {"type": "string", "description": "Tool name on that server."},
                        "arguments": {"type": "object", "description": "Arguments matching the tool's inputSchema."},
                        "detach": {
                            "type": "boolean",
                            "description": "Run in the background: returns a call_id at once; fetch with get_result.",
                        },
                    },
                    "required": ["server", "tool"],
                },
            ),
            types.Tool(
                name="get_result",
                description=(
                    "Fetch a detached call's result (status pending/done/failed) or a page of a large result. "
                    "Use the call_id from call_tool."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "call_id": {"type": "string", "description": "call_id from call_tool."},
                        "page": {"type": "integer", "minimum": 1, "default": 1},
                    },
                    "required": ["call_id"],
                },
                annotations=_READ_ONLY,
            ),
            types.Tool(
                name="list_resources",
                description="List a server's resources, resource templates and prompts.",
                input_schema={"type": "object", "properties": _SERVER_ARG, "required": ["server"]},
                annotations=_READ_ONLY,
            ),
            types.Tool(
                name="read_resource",
                description="Read one resource of a server by URI (see list_resources).",
                input_schema={
                    "type": "object",
                    "properties": {**_SERVER_ARG, "uri": {"type": "string", "description": "Resource URI."}},
                    "required": ["server", "uri"],
                },
                annotations=_READ_ONLY,
            ),
            types.Tool(
                name="get_prompt",
                description="Render one prompt of a server (see list_resources) with its arguments.",
                input_schema={
                    "type": "object",
                    "properties": {
                        **_SERVER_ARG,
                        "prompt": {"type": "string", "description": "Prompt name."},
                        "arguments": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                            "description": "Prompt arguments.",
                        },
                    },
                    "required": ["server", "prompt"],
                },
                annotations=_READ_ONLY,
            ),
        ]
        handlers: dict[str, ToolHandler] = {  # call_tool and get_result are dispatched by _on_call_tool
            "list_servers": self._list_servers,
            "search_tools": self._search_tools,
            "describe_tools": self._describe_tools,
            "list_resources": self._list_resources,
            "read_resource": self._read_resource,
            "get_prompt": self._get_prompt,
        }
        if self._activate_mode:
            toggle = types.ToolAnnotations(destructive_hint=False, idempotent_hint=True)
            server_only = {"type": "object", "properties": _SERVER_ARG, "required": ["server"]}
            tools += [
                types.Tool(
                    name="activate_server",
                    description=(
                        f"Add all tools of a server to your tool list as <server>{NATIVE_SEPARATOR}<tool>, "
                        "for repeated use. For a one-off call use call_tool instead."
                    ),
                    input_schema=server_only,
                    annotations=toggle,
                ),
                types.Tool(
                    name="deactivate_server",
                    description=f"Remove an activated server's <server>{NATIVE_SEPARATOR}<tool> tools again.",
                    input_schema=server_only,
                    annotations=toggle,
                ),
            ]
            handlers["activate_server"] = self._activate_server
            handlers["deactivate_server"] = self._deactivate_server
        return tools, handlers

    async def _list_servers(self, args: dict[str, Any]) -> tuple[types.CallToolResult, int]:
        rows = []
        for name, spec in self._specs.items():
            cached = self._catalog.get(name)
            fresh = cached is not None and self._catalog.is_fresh(spec)
            row: dict[str, Any] = {"name": name, "description": spec.description}
            if spec.tags:
                row["tags"] = list(spec.tags)
            row["status"] = self._manager.status(name)
            row["tool_count"] = len(self._allowed_cached(name)) if fresh else None
            if fresh and cached is not None and cached.instructions:
                row["has_usage_notes"] = True
            if spec.dynamic_tools:
                row["dynamic_tools"] = True  # the tool set changes at runtime (e.g. after a connect call)
            if fresh:
                resources, templates, prompts = _extras(cached)
                if resources or templates:
                    row["has_resources"] = True
                if prompts:
                    row["has_prompts"] = True
                if self._config.settings.serve_skills and (skills := skill_count(self._catalog, spec)):
                    row["skills"] = skills  # published by the upstream (io.modelcontextprotocol/skills)
            if (retry_in := self._manager.breaker(name)) is not None:
                row["breaker"] = "open"
                row["retry_in_s"] = math.ceil(retry_in)
            if self._activate_mode:
                row["active"] = name in self._active
            # The manager's own error, else one recorded by any process sharing the catalog.
            recorded_error = cached.error if cached and cached.fingerprint == spec.fingerprint() else None
            if row["status"] != "running" and (error := self._manager.last_error(name) or recorded_error):
                row["last_error"] = error
            rows.append(row)
        payload: dict[str, Any] = {"servers": rows}
        if self._config_error:
            payload["config_error"] = (
                f"The switchboard config was changed but could not be loaded, so the previous one is still in use: "
                f"{self._config_error}"
            )
        return _json_result(payload), len(rows)

    async def _search_tools(self, args: dict[str, Any]) -> tuple[types.CallToolResult, int]:
        query = _required_str(args, "query")
        server = _optional_str(args, "server")
        limit = args.get("limit", DEFAULT_SEARCH_LIMIT)
        if limit is None:
            limit = DEFAULT_SEARCH_LIMIT
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise _ToolError("Argument 'limit' must be an integer.")
        with_schema = args.get("with_schema") is True
        with_output = args.get("with_output_schema") is True
        specs = [self._spec(server)] if server else list(self._specs.values())
        for spec in specs:
            await self._refresh_if_dynamic(spec)
        settings = self._config.settings
        found = self._catalog.search(
            query,
            specs,
            limit=max(1, min(limit, MAX_SEARCH_LIMIT)),
            usage=await self._usage_counts(),
            aliases=self._config.aliases,
            usage_boost=settings.usage_boost,
        )
        confidence = search_confidence(found)
        if (extra := _META_EXTRA.get()) is not None:
            top = found[0] if found else None
            extra["confidence"] = confidence if found else "no_match"
            extra["top"] = None if top is None else f"{top.server}.{top.tool}" if top.tool else top.server
        schema_hits = 0 if not with_schema else 1 if confidence == "confident" else SCHEMA_HITS_AMBIGUOUS
        hits = []
        runtime = {spec.name: self._runtime_only(spec.name) for spec in specs}
        for hit in found:
            row: dict[str, Any] = {"server": hit.server}
            if hit.tool is None:
                row["summary"] = hit.summary
                row["note"] = f'Tools not indexed yet: call describe_tools(server="{hit.server}") to list them.'
            else:
                row["tool"] = hit.tool
                row["summary"] = hit.summary
                if hit.tool in runtime[hit.server]:
                    row["note"] = self._runtime_hint(hit.server)
                if schema_hits and (entry := self._catalog.find_tool(hit.server, hit.tool)) is not None:
                    schema_hits -= 1
                    row["input_schema"] = entry.input_schema
                    row["required"] = list((entry.input_schema or {}).get("required") or [])
                    if with_output and entry.output_schema:
                        row["output_schema"] = entry.output_schema
            row["why"] = list(hit.why)
            hits.append(row)
        if not hits:
            return _json_result(
                {
                    "confidence": "no_match",
                    "hits": [],
                    "hint": "No match. Try other keywords, or browse with list_servers / describe_tools.",
                }
            ), 0
        payload: dict[str, Any] = {"confidence": confidence, "hits": hits}
        unread = [
            name
            for name in dict.fromkeys(h["server"] for h in hits)
            if name not in self._notes_delivered and self._usage_notes(name)
        ]
        if unread:
            payload["hint"] = (
                f"{', '.join(unread)} {'has' if len(unread) == 1 else 'have'} usage notes: "
                "read them with describe_tools(server) before calling its tools."
            )
        return _json_result(payload), len(hits)

    async def _describe_tools(self, args: dict[str, Any]) -> tuple[types.CallToolResult, int]:
        server = _required_str(args, "server")
        spec = self._spec(server)
        wanted = args.get("tools")
        if isinstance(wanted, str):
            wanted = [wanted]
        if wanted is not None and not (isinstance(wanted, list) and all(isinstance(t, str) for t in wanted)):
            raise _ToolError("Argument 'tools' must be a list of tool names.")
        with_output = args.get("with_output_schema") is True
        await self._refresh_if_dynamic(spec)
        entries = await self._manager.list_tools(server, reason="describe")
        runtime = self._runtime_only(server)
        if wanted:
            by_name = {t.name: t for t in entries}
            if unknown := [t for t in wanted if t not in by_name]:
                names = list(by_name)
                details = " ".join(f"{t!r}.{_did_you_mean(t, names)}" for t in unknown)
                raise _ToolError(
                    f"Unknown tool(s) on server {server!r}: {details} Available: {', '.join(names)}.", "unknown_tool"
                )
            tools: list[dict[str, Any]] = [_tool_detail(by_name[t], with_output_schema=with_output) for t in wanted]
            payload: dict[str, Any] = {"server": server, "tools": tools}
        else:
            tools = [{"name": t.name, "summary": t.summary()} for t in entries]
            payload = {
                "server": server,
                "tools": tools,
                "hint": "describe_tools(server, tools=[...]) returns the input schemas.",
            }
        for tool in tools:
            if tool["name"] in runtime:
                tool["note"] = self._runtime_hint(server)
        resources, templates, prompts = _extras(self._catalog.get(server))
        if resources is not None or templates is not None:
            payload["resource_count"] = len(resources or []) + len(templates or [])
        if prompts is not None:
            payload["prompt_count"] = len(prompts)
        if resources or templates or prompts:
            payload.setdefault("hint", "")
            payload["hint"] = (payload["hint"] + " list_resources(server) lists resources and prompts.").strip()
        if instructions := self._usage_notes(server):
            if server not in self._notes_delivered or args.get("notes") is True:
                payload["instructions"] = instructions
                self._notes_delivered.add(server)
            else:
                payload["instructions"] = NOTES_SHOWN
        return _json_result(payload), len(payload["tools"])

    async def _list_resources(self, args: dict[str, Any]) -> tuple[types.CallToolResult, int]:
        server = _required_str(args, "server")
        self._spec(server)
        await self._manager.list_tools(server, reason="describe")  # indexes (and lists resources) lazily
        cached = self._catalog.get(server)
        resources, templates, prompts = _extras(cached)
        payload: dict[str, Any] = {"server": server}
        for key, items in (("resources", resources), ("resource_templates", templates), ("prompts", prompts)):
            if items is not None:
                payload[key] = items
        skills = [
            {"name": s["frontmatter"]["name"], "description": s["frontmatter"].get("description"), "uri": s["uri"]}
            for s in (upstream_skills(server, cached) if self._config.settings.serve_skills else [])
        ]
        self._manager.refresh_stale_skills()
        if skills:
            payload["skills"] = skills  # each skill's SKILL.md; read it (and its files) with read_resource
        count = len(resources or []) + len(templates or []) + len(prompts or []) + len(skills)
        if count:
            payload["hint"] = (
                "read_resource(server, uri) reads a resource; get_prompt(server, prompt, arguments) renders a prompt."
            )
        else:
            payload["note"] = f"{server!r} offers no resources or prompts."
        return _json_result(payload), count

    async def _read_resource(self, args: dict[str, Any]) -> tuple[types.CallToolResult, int]:
        server = _required_str(args, "server")
        uri = _required_str(args, "uri")
        gateway_source: Source | None = None
        index: SkillIndex | None = None
        if uri.startswith("skill://") and self._config.settings.serve_skills:
            # The gateway's own skill URIs (server "switchboard", or the upstream that owns a
            # passed-through skill): served like resources/read, for clients without native skills.
            index = await anyio.to_thread.run_sync(self._skill_index)
            found = index.resolve(uri)
            owner = found.server if isinstance(found, Upstream) else SERVER_NAME
            if found is not None and server in (owner, SERVER_NAME):
                gateway_source = found
        if gateway_source is not None and index is not None:
            try:
                contents = await self._read_skill_file(index, uri, gateway_source, via="read_resource")
            except MCPError as exc:
                raise _ToolError(exc.error.message, "upstream_error") from None
        else:
            if server == SERVER_NAME and server not in self._config.servers:
                raise _ToolError(f"Unknown switchboard skill URI {uri!r} (skill URIs start with skill://switchboard/).")
            self._spec(server)
            contents = list((await self._manager.read_resource(server, uri)).contents)
        result = types.CallToolResult(content=[_content_block(item) for item in contents])
        trace = CallTrace(server, "read_resource", "call_tool", {"uri": uri})
        final, _pages = await self._spool_if_large(trace, result)
        return final, len(contents)

    async def _get_prompt(self, args: dict[str, Any]) -> tuple[types.CallToolResult, int]:
        server = _required_str(args, "server")
        prompt = _required_str(args, "prompt")
        self._spec(server)
        raw = _arguments_arg(args.get("arguments"))
        arguments = None if raw is None else {k: v if isinstance(v, str) else json.dumps(v) for k, v in raw.items()}
        result = await self._manager.get_prompt(server, prompt, arguments)
        payload = result.model_dump(by_alias=True, mode="json", exclude_none=True, include={"description", "messages"})
        return _json_result({"server": server, "prompt": prompt, **payload}), len(result.messages)

    async def _usage_counts(self) -> dict[tuple[str, str], int] | None:
        """Successful calls per (server, tool) from the event log, for search ranking (None on failure)."""
        if self._config.settings.usage_boost <= 0:
            return None
        try:
            from .usage import usage_counts

            window = self._config.settings.usage_window_days
            return await anyio.to_thread.run_sync(lambda: usage_counts(window))
        except Exception:
            logger.debug("could not count tool usage", exc_info=True)
            return None

    async def _activate_server(self, args: dict[str, Any]) -> tuple[types.CallToolResult, int]:
        server = _required_str(args, "server")
        self._spec(server)
        await self._manager.list_tools(server, reason="activate")
        if server not in self._active:
            self._active[server] = None
            await self._announce_tools_changed()
        names = [name for name, entry in self._native_tools().items() if entry.server == server]
        return _json_result({"activated": server, "tools": names}), len(names)

    async def _deactivate_server(self, args: dict[str, Any]) -> tuple[types.CallToolResult, int]:
        server = _required_str(args, "server")
        self._spec(server)
        if server in self._active:
            del self._active[server]
            await self._announce_tools_changed()
        return _json_result({"deactivated": server}), 0

    # ------------------------------------------------------------------ helpers

    def _spec(self, server: str) -> ServerSpec:
        spec = self._specs.get(server)
        if spec is not None:
            return spec
        names = list(self._specs)
        reason = "is disabled in the switchboard config" if server in self._config.servers else "is not a known server"
        broken = f" (The config file has an error, so recent changes are not loaded: {self._config_error})"
        raise _ToolError(
            f"{server!r} {reason}.{_did_you_mean(server, names)} Available servers: {', '.join(names) or 'none'}."
            + (broken if self._config_error else ""),
            "unknown_tool",
        )

    def _resolve_pins(self, *, log: bool = False) -> list[ToolEntry]:
        """Cached entries of the pinned tools (``server`` pins all its tools, ``server__tool`` one).

        Never starts anything: a pin without a cached entry is skipped (logged when ``log``).
        """
        entries: list[ToolEntry] = []
        for server, tool in self._config.pinned():
            pin = server if tool is None else f"{server}{NATIVE_SEPARATOR}{tool}"
            if server not in self._specs:
                if log:
                    logger.info("pin %r names a disabled server; skipped", pin)
                continue
            cached = self._allowed_cached(server) if self._catalog.is_fresh(self._specs[server]) else []
            chosen = [e for e in cached if tool is None or e.name == tool]
            if not chosen and log:
                logger.info("pin %r has no cached tool (index the server first); skipped", pin)
            entries += chosen
        return entries

    def _pinned_servers(self) -> set[str]:
        return {server for server, _tool in self._config.pinned()}

    def _native_tools(self) -> dict[str, ToolEntry]:
        """``<server>__<tool>`` name -> entry for every pinned tool, then every activated server's tools.

        Names can collide (server ``a`` + tool ``b__c`` vs. server ``a__b`` + tool ``c``, or a
        meta-tool name); the first one wins and the others are left out.
        """
        tools: dict[str, ToolEntry] = {}
        taken = {t.name for t in self._meta_tools}
        pinned = self._pins_frozen if self._pins_frozen is not None else self._resolve_pins()
        active = [entry for server in self._active for entry in self._allowed_cached(server)]
        for entry in [*pinned, *active]:
            name = f"{entry.server}{NATIVE_SEPARATOR}{entry.name}"
            if name in tools or name in taken:
                if tools.get(name) is not entry:
                    logger.debug("not listing %s.%s: the name %s is already taken", entry.server, entry.name, name)
                continue
            tools[name] = entry
        return tools

    def _split_native(self, name: str) -> tuple[str, str] | None:
        """(server, tool) for an unlisted ``<server>__<tool>`` name; the longest matching server wins."""
        sep_len = len(NATIVE_SEPARATOR)
        servers = [s for s in self._specs if name.startswith(s + NATIVE_SEPARATOR) and len(name) > len(s) + sep_len]
        if not servers:
            return None
        server = max(servers, key=len)
        return server, name[len(server) + sep_len :]

    def _allowed_cached(self, server: str) -> list[ToolEntry]:
        cached = self._catalog.get(server)
        spec = self._specs[server]
        return [t for t in cached.tools if spec.tool_allowed(t.name)] if cached else []

    def _usage_notes(self, server: str) -> str | None:
        """The upstream's instructions, cached under the server's current fingerprint."""
        cached = self._catalog.get(server)
        if cached is None or cached.fingerprint != self._specs[server].fingerprint():
            return None
        return cached.instructions

    def _runtime_only(self, server: str) -> set[str]:
        """Cached tools of a ``dynamic_tools`` server not running here that appeared only at runtime.

        They come from an earlier run (e.g. Colab's notebook tools after a browser connect): a
        fresh start of the server lacks them until the setup call is made again.
        """
        if not self._specs[server].dynamic_tools or self._manager.status(server) == "running":
            return set()
        cached = self._catalog.get(server)
        return set(cached.runtime_tools()) if cached is not None else set()

    def _runtime_hint(self, server: str) -> str:
        """Why a dynamic server's tool may be missing, naming the tools it has right after a start."""
        cached = self._catalog.get(server)
        spec = self._specs[server]
        base = [n for n in (cached.base_tools or []) if spec.tool_allowed(n)] if cached else []
        setup = f" such as {_truncate(', '.join(base), 120)}" if base else ""
        return f"The tools of {server!r} change at runtime: some exist only after a setup call{setup}."

    async def _refresh_if_dynamic(self, spec: ServerSpec) -> None:
        """Re-list a running ``dynamic_tools`` server, whose cached tool set may be outdated."""
        if spec.dynamic_tools and self._manager.status(spec.name) == "running":
            await self._manager.refresh_tools(spec.name)

    async def _prepare_call(self, server: str, tool: str, arguments: dict[str, Any] | None = None) -> list[str]:
        """Check that ``tool`` exists, may be called and gets plausible arguments; returns the
        server's tool names before the call.

        A server not running yet is started here, so the check uses the tools of *this* run, not
        a cache from an earlier one (a dynamic server's runtime tools are gone after a restart).
        Arguments are checked against the cached inputSchema *before* that start whenever the
        cache can be trusted for the tool (not a runtime-only tool of a dynamic server), so a
        wrong call costs no cold start.
        """
        spec = self._spec(server)
        if not spec.tool_allowed(tool):
            raise _ToolError(
                f"Tool {tool!r} of server {server!r} is blocked by the switchboard config (allow_tools/deny_tools).",
                "denied",
            )
        was_cached = self._catalog.is_fresh(spec)
        running = self._manager.status(server) == "running"
        before = names = [t.name for t in await self._manager.list_tools(server, reason="call")]
        refreshed = False
        if tool not in names and was_cached:  # the cache may predate a new upstream tool
            before = names = [t.name for t in await self._manager.list_tools(server, refresh=True, reason="call")]
            refreshed = True
        live = running or refreshed or not was_cached  # names come from this run of the server
        validated = False
        if tool in names and (live or not spec.dynamic_tools or tool in self._base_tools(server)):
            self._check_arguments(spec, tool, arguments)
            validated = True
        if not live:
            await self._manager.ensure_started(server, reason="call")  # re-indexes: changes show in the notes
            names = [t.name for t in self._allowed_cached(server)]
        if tool not in names:
            hint = f" {self._runtime_hint(server)}" if spec.dynamic_tools else ""
            raise _ToolError(
                f"Unknown tool {tool!r} on server {server!r}.{_did_you_mean(tool, names)} "
                f"Available: {', '.join(names) or 'none'}.{hint}",
                "unknown_tool",
            )
        if not validated:
            self._check_arguments(spec, tool, arguments)
        return before

    def _base_tools(self, server: str) -> set[str]:
        cached = self._catalog.get(server)
        return set(cached.base_tools or []) if cached is not None else set()

    def _check_arguments(self, spec: ServerSpec, tool: str, arguments: dict[str, Any] | None) -> None:
        """Reject arguments that clearly do not fit the tool's cached inputSchema (see validation.py)."""
        if not spec.validate_arguments:
            return
        entry = self._catalog.find_tool(spec.name, tool)
        if entry is None:
            return
        if problems := check_arguments(entry.input_schema, arguments):
            raise _ToolError(
                invalid_arguments_message(spec.name, tool, problems, entry.input_schema), "invalid_arguments"
            )

    # ------------------------------------------------------------------ read cache and polling

    def _cached_result(self, key: tuple[str, str, str]) -> tuple[float, types.CallToolResult] | None:
        """(age in seconds, result) of an identical read-only call within the server's read_cache_seconds."""
        spec = self._specs.get(key[0])
        hit = self._read_cache.get(key)
        if hit is None or spec is None:
            return None
        age = time.perf_counter() - hit[0]
        if age > spec.read_cache_seconds:
            del self._read_cache[key]
            return None
        return age, hit[1]

    def _cache_result(self, key: tuple[str, str, str], result: types.CallToolResult) -> None:
        """Remember a successful read-only result (bounded: entries and size); errors are never cached."""
        spec = self._specs.get(key[0])
        if spec is None or spec.read_cache_seconds <= 0 or result.is_error:
            return
        try:
            if min_size(result) > READ_CACHE_MAX_BYTES or result_size(result) > READ_CACHE_MAX_BYTES:
                return
        except Exception:  # noqa: BLE001 - an unmeasurable result is simply not cached
            return
        self._read_cache[key] = (time.perf_counter(), result)
        self._read_cache.move_to_end(key)
        while len(self._read_cache) > READ_CACHE_MAX_ENTRIES:
            self._read_cache.popitem(last=False)

    def _poll_hint(self, key: tuple[str, str, str]) -> types.TextContent | None:
        """A tip about the server's ``wait*`` tool when the same read-only call keeps repeating.

        Counted per (server, tool, arguments): ``POLL_HINT_CALLS`` calls within ``POLL_WINDOW``
        seconds; shown at most once per window, and only if the server has a tool named ``*wait*``.
        """
        now = time.perf_counter()
        times = self._polls.pop(key, None) or deque()
        times.append(now)
        while times and now - times[0] > POLL_WINDOW:
            times.popleft()
        self._polls[key] = times  # most recently used last
        while len(self._polls) > POLL_KEYS_MAX:
            self._polls.popitem(last=False)
        if len(times) < POLL_HINT_CALLS or now - self._poll_hinted.get(key, -math.inf) < POLL_WINDOW:
            return None
        server, tool, _digest = key
        waits = [e for e in self._allowed_cached(server) if "wait" in e.name.lower() and e.name != tool]
        if not waits:
            return None
        best = max(waits, key=lambda e: similarity(tool, e.name))
        self._poll_hinted[key] = now
        summary = _truncate(best.summary(), 120)
        about = f" ({summary})" if summary else ""
        return types.TextContent(
            text=f"switchboard: tip: {server}.{tool} was called {len(times)} times with the same arguments "
            f"in {POLL_WINDOW / 60:g} min; {server}.{best.name}{about} can wait for a change instead of polling."
        )

    # ------------------------------------------------------------------ config reload

    async def check_config(self) -> None:
        """Apply the config file if it changed since it was last read (cheap: one stat per request)."""
        if not self._watch_config:
            return
        if _config_signature(self._config.path) == self._config_sig:
            return
        async with self._reload_lock:
            signature = _config_signature(self._config.path)
            if signature == self._config_sig:
                return
            self._config_sig = signature
            await self._reload(signature)

    async def _reload(self, signature: tuple[int, int] | None) -> None:
        """Load the changed config and apply it; an invalid one keeps the running config (logged and
        shown in list_servers). Emits ``config_reload``."""
        path = self._config.path
        assert path is not None
        try:
            if signature is None:
                raise ConfigError(f"{path}: the config file is missing or unreadable")
            new = (await anyio.to_thread.run_sync(load_config, path)).for_profile(self._profile)
        except ConfigError as exc:
            self._config_error = str(exc)
            logger.warning("config reload failed; keeping the running config: %s", exc)
            self._events.emit(
                "config_reload",
                ok=False,
                added=[],
                removed=[],
                changed=[],
                settings_changed=False,
                error=clip(scrub_text(str(exc)), MAX_ERROR_CHARS),
            )
            return
        self._config_error = None
        old = self._config
        old_specs, new_specs = dict(self._specs), {spec.name: spec for spec in new.enabled_servers()}
        added = [n for n in new_specs if n not in old_specs]
        removed = [n for n in old_specs if n not in new_specs]
        changed = [n for n in new_specs if n in old_specs and new_specs[n] != old_specs[n]]
        settings_changed = new.settings != old.settings
        other = (new.pins, dict(new.aliases), dict(new.profiles)) != (old.pins, dict(old.aliases), dict(old.profiles))
        if not (added or removed or changed or settings_changed or other):
            self._config = new  # e.g. only comments changed
            return
        if new.settings.expose != old.settings.expose:
            logger.warning("settings.expose changed; a running gateway keeps %r until restarted", old.settings.expose)
        exposed_before = self._exposed_tools()
        # Everything requests may look at is switched before the first await (stopping upstreams).
        self._config, self._specs = new, new_specs
        self._spool = Spool(ttl_hours=new.settings.spool_ttl_hours)
        for name in [n for n in self._active if n not in new_specs]:
            del self._active[name]
        gone = set(removed) | set(changed)
        for key in [k for k in self._read_cache if k[0] in gone]:
            del self._read_cache[key]
        self._meta_tools, self._handlers = self._define_meta_tools()
        if not self._activate_mode:
            self._pins_frozen = self._resolve_pins(log=True)
        stopped = await self._manager.apply_config(new)
        tools_changed = self._exposed_tools() != exposed_before
        logger.info(
            "config reloaded: added=%s removed=%s changed=%s settings_changed=%s stopped=%s",
            added, removed, changed, settings_changed, stopped,
        )  # fmt: skip
        self._events.emit(
            "config_reload",
            ok=True,
            added=added,
            removed=removed,
            changed=changed,
            settings_changed=settings_changed,
            stopped=stopped,
            tools_changed=tools_changed,
            error=None,
        )
        if tools_changed:
            await self._announce_tools_changed()

    def _exposed_tools(self) -> list[str]:
        """The natively listed tools (names and schemas), to tell whether a reload changed the list."""
        return [
            _native_tool(name, entry).model_dump_json(by_alias=True, exclude_none=True)
            for name, entry in self._native_tools().items()
        ]

    async def _notes_after_call(
        self, server: str, before: list[str], result: types.CallToolResult
    ) -> list[types.TextContent]:
        """Usage notes (once per session) and a tools-changed note to append to a call's result."""
        if self._specs[server].dynamic_tools:
            await self._manager.refresh_tools(server)
        else:
            await self._manager.settle_tools(server)
        notes: list[types.TextContent] = []
        forward = self._config.settings.forward_instructions and server not in self._notes_delivered
        if forward and not result.is_error and (instructions := self._usage_notes(server)):
            self._notes_delivered.add(server)
            notes.append(
                types.TextContent(text=f"[switchboard] Usage notes from {server} (shown once):\n{instructions}")
            )
        after = [t.name for t in self._allowed_cached(server)]
        changes = [f"+{n}" for n in after if n not in before] + [f"-{n}" for n in before if n not in after]
        if changes:
            notes.append(
                types.TextContent(
                    text=f"[switchboard] {server} tools changed: {', '.join(changes)}. "
                    f'Use describe_tools("{server}") to see them.'
                )
            )
        return notes

    async def _announce_tools_changed(self) -> None:
        """Tell the client its tool list changed (handshake era directly, 2026 era via listen streams)."""
        await self._bus.publish(ToolsListChanged())
        if self._session is not None:
            await self._session.send_tool_list_changed()


def _str_or_none(args: Mapping[str, Any], key: str) -> str | None:
    value = args.get(key)
    return value if isinstance(value, str) and value else None


def _content_block(item: types.TextResourceContents | types.BlobResourceContents) -> types.ContentBlock:
    """A resource's contents as a tool-result block (text as text, images/audio natively)."""
    if isinstance(item, types.TextResourceContents):
        return types.TextContent(text=item.text)
    mime = item.mime_type or ""
    if mime.startswith("image/"):
        return types.ImageContent(data=item.blob, mime_type=mime)
    if mime.startswith("audio/"):
        return types.AudioContent(data=item.blob, mime_type=mime)
    return types.EmbeddedResource(resource=item)


def _call_tool_target(args: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None]:
    """(server, tool, arguments) of a ``call_tool`` request; flat tool arguments are accepted."""
    server, tool = _required_str(args, "server"), _required_str(args, "tool")
    arguments = _arguments_arg(args.get("arguments"))
    if extra := {k: v for k, v in args.items() if k not in ("server", "tool", "arguments")}:
        if arguments is not None:
            raise _ToolError(f"Unexpected top-level keys {sorted(extra)}; pass every tool argument inside `arguments`.")
        arguments = extra  # tool arguments given flat, next to server/tool
    return server, tool, arguments


def build_server(config: Config, manager: UpstreamManager, catalog: Catalog) -> Server[Any]:
    """The switchboard's lowlevel MCP server; ``manager`` must be entered while it serves."""
    return Gateway(config, manager, catalog).server


# --------------------------------------------------------------------------- stdio entry point


class _DaemonStdin(anyio.AsyncFile[str]):
    """stdin whose lines are read on a daemon thread, so a blocked read never delays shutdown.

    anyio's own file wrapper reads on a non-daemon worker thread that cannot be cancelled,
    which would keep the process alive after a signal until the client wrote another line.
    The thread uses raw ``os.read`` on the descriptor: a daemon thread parked inside
    ``sys.stdin.buffer`` would hold its lock and abort interpreter shutdown.
    """

    async def __aiter__(self) -> AsyncIterator[str]:
        send, receive = anyio.create_memory_object_stream[str]()
        token = anyio.lowlevel.current_token()
        fd = self.wrapped.fileno()
        threading.Thread(target=_pump_lines, args=(fd, send, token), name="switchboard-stdin", daemon=True).start()
        async with receive:
            async for line in receive:
                yield line


def _pump_lines(fd: int, send: MemoryObjectSendStream[str], token: anyio.lowlevel.EventLoopToken) -> None:
    """Forward newline-terminated lines read from ``fd`` until EOF, then close ``send``."""
    pending = b""
    try:
        while chunk := os.read(fd, STDIN_CHUNK):
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                anyio.from_thread.run(send.send, line.decode("utf-8", errors="replace") + "\n", token=token)
        if pending.strip():
            anyio.from_thread.run(send.send, pending.decode("utf-8", errors="replace"), token=token)
    except (anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.RunFinishedError, OSError):
        pass  # reader gone, event loop finished or stdin broken
    finally:
        with suppress(anyio.RunFinishedError):
            anyio.from_thread.run_sync(send.close, token=token)


def _parent_exited_probe() -> Callable[[], bool] | None:
    """A cheap "has the parent process exited?" check, or None when it cannot be watched."""
    ppid = os.getppid()
    if sys.platform == "win32":
        import ctypes

        synchronize, wait_object_0 = 0x00100000, 0
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(synchronize, False, ppid)  # held open, so the pid cannot be reused
        if not handle:
            return None
        return lambda: kernel32.WaitForSingleObject(handle, 0) == wait_object_0
    if ppid <= 1:
        return None
    return lambda: os.getppid() != ppid


class _StopRecorder:
    """Writes ``gateway_stop`` exactly once, from whichever exit path gets there first.

    The normal path is the end of ``serve_stdio`` (stdin EOF, a POSIX signal, the parent exiting);
    ``atexit`` and, on Windows, a console control handler (Ctrl+Break, console close, logoff,
    shutdown: the process is terminated right after the handler returns) are fallbacks. A hard
    kill (TerminateProcess, SIGKILL) cannot be caught: readers should treat a gateway without
    ``gateway_stop`` as ended at its last event.
    """

    def __init__(self, events: EventLog, calls: Callable[[], int]) -> None:
        self._events = events
        self._calls = calls
        self._started = time.perf_counter()
        self._lock = threading.Lock()
        self._done = False
        self.reason = "eof"  # why serve_stdio is ending (set by the watchers below)

    def record(self, reason: str | None = None) -> None:
        with self._lock:
            if self._done:
                return
            self._done = True
        try:
            calls = self._calls()
        except Exception:  # noqa: BLE001 - a stop record without the count beats none
            calls = 0
        self._events.emit(
            "gateway_stop", uptime_s=round(time.perf_counter() - self._started, 3), calls=calls, reason=reason or self.reason
        )


_CONSOLE_EVENTS = {1: "ctrl_break", 2: "console_close", 5: "logoff", 6: "shutdown"}  # CTRL_C goes via KeyboardInterrupt


def _install_console_handler(on_event: Callable[[str], None]) -> Callable[[], None] | None:
    """Windows: call ``on_event(name)`` on Ctrl+Break / console close / logoff / shutdown, then let the
    default handling (termination) proceed. Returns an uninstaller; None elsewhere or on failure."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def handler(ctrl_type: int) -> bool:
            if (name := _CONSOLE_EVENTS.get(ctrl_type)) is not None:
                with suppress(Exception):
                    on_event(name)
            return False  # not handled: the next handler (finally the default: exit) runs

        callback = handler_type(handler)
        if not kernel32.SetConsoleCtrlHandler(callback, True):
            return None
    except Exception:  # best effort
        logger.debug("could not install a console control handler", exc_info=True)
        return None

    def uninstall() -> None:
        kernel32.SetConsoleCtrlHandler(callback, False)  # also keeps ``callback`` alive until then

    return uninstall


async def _cancel_when_parent_exits(scope: anyio.CancelScope, stop: _StopRecorder | None = None) -> None:
    probe = _parent_exited_probe()
    if probe is None:
        return
    while not probe():
        await anyio.sleep(PARENT_POLL_INTERVAL)
    logger.info("parent process exited; shutting down")
    if stop is not None:
        stop.reason = "parent_exit"
    scope.cancel()


async def _cancel_on_signals(scope: anyio.CancelScope, stop: _StopRecorder | None = None) -> None:
    """Cancel ``scope`` on SIGINT/SIGTERM/SIGHUP (POSIX; on Windows Ctrl+C cancels the main task already)."""
    if sys.platform == "win32":
        return
    with anyio.open_signal_receiver(signal.SIGINT, signal.SIGTERM, signal.SIGHUP) as signals:
        async for signum in signals:
            logger.info("received signal %s; shutting down", signal.Signals(signum).name)
            if stop is not None:
                stop.reason = f"signal:{signal.Signals(signum).name}"
            scope.cancel()
            return


async def _purge_spool(spool: Spool) -> None:
    """Delete expired spool files now and every hour."""
    while True:
        try:
            if removed := await anyio.to_thread.run_sync(spool.purge):
                logger.info("removed %d expired spool files", removed)
        except Exception:
            logger.warning("could not clean up the result spool %s", spool.directory, exc_info=True)
        await anyio.sleep(SPOOL_PURGE_INTERVAL)


def _schema_tokens(config: Config, catalog: Catalog) -> dict[str, int] | None:
    """``{"eager", "lazy", "unindexed"}`` token estimates for ``gateway_start`` (None when they cannot
    be computed). ``unindexed`` counts enabled servers without a fresh catalog: their eager cost is
    unknown (counted as 0), so ``eager - lazy`` understates the savings while it is non-zero."""
    try:
        from .bench import estimate_tokens

        tokens = estimate_tokens(config, catalog)
        return {
            "eager": int(tokens["eager"]),
            "lazy": int(tokens["lazy"]),
            "unindexed": len(tokens["unindexed"]),
            "describe": int(tokens["describe"]),  # describe_tools(server, all tools) of every server, summed
            "output_schema": int(tokens["output_schema"]),  # of that, outputSchemas now left out by default
        }
    except Exception:
        logger.warning("could not estimate schema tokens", exc_info=True)
        return None


def _start_logging(path: Path) -> logging.Handler:
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    logging.getLogger("mcp").setLevel(logging.WARNING)
    logging.captureWarnings(True)
    return handler


def _stop_logging(handler: logging.Handler) -> None:
    logging.captureWarnings(False)
    logging.getLogger().removeHandler(handler)
    handler.close()


async def serve_stdio(config: Config, *, profile: str | None = None) -> None:
    """Serve the gateway over stdin/stdout until stdin closes, a signal arrives or the parent exits.

    Owns the ``UpstreamManager``: every upstream is stopped on the way out. stdout carries
    MCP frames only (the SDK diverts fd 1 to stderr while serving); logs go to
    ``state_home()/logs/gateway.log``.
    """
    config = config.for_profile(profile)
    settings = config.settings
    log_dir = state_home() / "logs"
    handler = _start_logging(log_dir / "gateway.log")
    catalog = Catalog()
    event_root = events_dir()
    events = EventLog(event_root, profile=profile) if settings.events else EventLog.disabled()
    gateway: Gateway | None = None
    stop = _StopRecorder(events, lambda: gateway.calls if gateway is not None else 0)
    atexit.register(stop.record, "atexit")
    uninstall_console = _install_console_handler(stop.record)

    async def on_tools_changed(server: str) -> None:
        if gateway is not None:
            await gateway.upstream_tools_changed(server)

    try:
        logger.info(
            "gateway %s (build %s) starting: config=%s profile=%s servers=%s events=%s",
            __version__,
            build_id(),
            config.path,
            profile,
            ", ".join(s.name for s in config.enabled_servers()) or "none",
            events.gw if events.enabled else "off",
        )
        try:
            removed = await anyio.to_thread.run_sync(cleanup_events, event_root, settings.event_retention_days)
            if removed:
                logger.info("removed event logs older than %d days: %s", settings.event_retention_days, removed)
        except Exception:
            logger.warning("could not clean up old event logs in %s", event_root, exc_info=True)
        events.emit(
            "gateway_start",
            version=__version__,
            build=build_id(),
            config_path=str(config.path) if config.path else None,
            servers=[s.name for s in config.enabled_servers()],
            expose=settings.expose,
            schema_tokens=_schema_tokens(config, catalog) if events.enabled else None,
        )
        async with UpstreamManager(
            config, catalog, log_dir=log_dir, on_tools_changed=on_tools_changed, events=events
        ) as manager:
            gateway = Gateway(config, manager, catalog, events=events, watch_config=True, profile=profile)
            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_on_signals, tg.cancel_scope, stop)
                tg.start_soon(_cancel_when_parent_exits, tg.cancel_scope, stop)
                tg.start_soon(_purge_spool, Spool(ttl_hours=settings.spool_ttl_hours))
                async with stdio_server(stdin=_DaemonStdin(sys.stdin)) as (read_stream, write_stream):
                    server = gateway.server
                    await server.run(read_stream, write_stream, server.create_initialization_options())
                tg.cancel_scope.cancel()
    except BaseException as exc:
        if isinstance(exc, anyio.get_cancelled_exc_class()):
            stop.reason = "cancelled"  # from outside (Ctrl+C on Windows); our own cancels stay inside
        else:
            stop.reason = "keyboard_interrupt" if isinstance(exc, KeyboardInterrupt) else "error"
        raise
    finally:
        stop.record()
        atexit.unregister(stop.record)
        if uninstall_console is not None:
            with suppress(Exception):
                uninstall_console()
        events.close()
        logger.info("gateway stopped")
        _stop_logging(handler)
