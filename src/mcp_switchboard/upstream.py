"""Lazy lifecycle management of upstream MCP servers.

Every live upstream connection is owned by one supervisor task running in the manager's
task group: it enters the transport and ``ClientSession`` context managers, initializes,
indexes the tools, signals readiness and then parks until it is asked to stop or the
transport dies; teardown happens in that same task, as anyio requires. Other tasks only
use the shared ``ClientSession``.

On Windows the SDK's stdio transport resolves ``npx``/``uvx``/``.cmd`` shims via
``shutil.which`` and puts each child in a Job Object, so stopping a server also kills its
descendants (e.g. ``npx`` -> ``node``). On POSIX each stdio upstream is started as the leader
of its own session (and so its own process group), and the whole group is signalled when the
connection ends, also when the server itself exited cleanly after its stdin closed (the SDK
only kills the group when the server outlives the grace period). Nothing outside that group
is ever signalled.

Catalog writes run on a worker thread and never fail a lifecycle path: a cache that cannot
be written (locked by another process, disk full) is logged and kept in memory.

Lifecycle facts (starts, failed starts, stops with their reason, tool-set changes, circuit
breaker changes) go to the optional ``EventLog``.

Circuit breaker: ``settings.breaker_failures`` consecutive failed *starts* open a server's
breaker for ``settings.breaker_cooldown`` seconds, during which starting it fails fast
(``UpstreamError`` of kind ``breaker_open``); after that one start is let through (half-open):
success closes the breaker, failure re-opens it.

Elicitation: upstream sessions advertise the elicitation capability only while
``advertise_elicitation`` is set (the gateway sets it when its own client supports elicitation);
``elicitation/create`` requests from an upstream go to ``elicitation_handler``.
"""

from __future__ import annotations

import functools
import logging
import math
import os
import signal
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Self, TextIO
from urllib.parse import urlsplit

import anyio
import anyio.lowlevel
import anyio.to_thread
import httpx2
import mcp_types as types
from anyio.abc import TaskGroup
from anyio.streams.memory import MemoryObjectReceiveStream
from mcp.client._transport import ReadStream, TransportStreams
from mcp.client.session import ClientRequestContext, ClientSession, IncomingMessage
import mcp.client.stdio as _sdk_stdio
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.dispatcher import ProgressFnT
from mcp.shared.exceptions import MCPError
from mcp.shared.message import SessionMessage
from pydantic import TypeAdapter

from . import __version__
from .catalog import Catalog, ToolEntry
from .config import Config, ConfigError, ServerSpec, state_home
from .events import MAX_ERROR_CHARS, EventLog, clip, scrub_text
from .skills import EXTENSION as SKILLS_EXTENSION, SKILL_TTL_MS, check_upstream_entry, usable_upstream_skills

logger = logging.getLogger(__name__)
# Lifecycle times use time.perf_counter: time.monotonic ticks only every 15.6 ms on Windows,
# which ties the least-recently-used order of servers used within one tick.

Status = Literal["stopped", "starting", "running", "failed"]
StartReason = Literal["call", "describe", "search", "index", "activate", "skill"]
StopReason = Literal["idle", "evicted", "shutdown", "crash", "manual", "timeout", "config"]
ErrorKind = Literal[
    "upstream_error", "start_failed", "timeout", "denied", "unknown_tool", "crash", "rejected", "breaker_open",
    "malformed_response", "invalid_arguments",
]
ElicitationHandler = Callable[[str, types.ElicitRequestParams], Awaitable[types.ElicitResult | types.ErrorData]]

STDERR_TAIL_LINES = 20
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_REAP_INTERVAL = 15.0
MIN_REAP_INTERVAL = 0.05
WEDGE_PING_TIMEOUT = 5.0
HTTP_CONNECT_TIMEOUT = 30.0
MIN_HTTP_READ_TIMEOUT = 300.0  # the SDK default; raised to outlast call_timeout / idle_timeout
RELIST_TIMEOUT = 5.0  # bound for re-listing a running server's tools around a call
SETTLE_POLL_INTERVAL = 0.02
GROUP_KILL_GRACE = 2.0  # POSIX: SIGTERM to a stopped upstream's process group, then SIGKILL after this
GROUP_POLL_INTERVAL = 0.02
CLIENT_INFO = types.Implementation(name="mcp-switchboard", version=__version__)
MAX_SKILL_PAGES = 100  # bound for paging through an upstream's skills/list
SKILLS_LIST_TIMEOUT = 3.0  # total bound for listing an upstream's skills (it delays the start)
SKILLS_RETRY = 600.0  # an upstream whose skills/list timed out is not asked again this long
_RAW_RESULT: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])
_RawRequest = types.Request[dict[str, Any] | None, str]


class UpstreamError(Exception):
    """A user/LLM-facing failure to reach or use an upstream server; ``kind`` classifies it for the event log."""

    def __init__(self, message: str, kind: ErrorKind = "upstream_error") -> None:
        super().__init__(message)
        self.kind: ErrorKind = kind


@dataclass
class Launch:
    """A start of an upstream initiated by the current task (see ``track_launches``)."""

    server: str
    startup_ms: int | None = None  # set once the server is ready


@dataclass(frozen=True)
class ToolDiff:
    """How an indexing pass changed a server's cached tool set."""

    count: int
    added: list[str]
    removed: list[str]

    @property
    def changed(self) -> bool:
        return bool(self.added or self.removed)


_launches: ContextVar[list[Launch] | None] = ContextVar("switchboard_launches", default=None)


@contextmanager
def track_launches() -> Iterator[list[Launch]]:
    """Collect the upstream starts this task triggers (e.g. to tell a call's cold start)."""
    launches: list[Launch] = []
    token = _launches.set(launches)
    try:
        yield launches
    finally:
        _launches.reset(token)


class _PassthroughSession(ClientSession):
    """Client session that returns tool results unvalidated.

    The gateway forwards results unchanged; judging ``structuredContent`` against the
    upstream's outputSchema is left to whoever consumes them, so a sloppy schema never
    turns a useful answer into an error. The elicitation capability is advertised only when
    ``advertise_elicitation`` is true (the callback is always installed, to log refusals).
    """

    def __init__(self, *args: Any, advertise_elicitation: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._advertise_elicitation = advertise_elicitation

    def _build_capabilities(self, version: str) -> types.ClientCapabilities:
        capabilities = super()._build_capabilities(version)
        if not self._advertise_elicitation:
            capabilities = capabilities.model_copy(update={"elicitation": None})
        return capabilities

    async def validate_tool_result(self, name: str, result: types.CallToolResult) -> None:
        return None


class _CallWaiter:
    """A tools/call awaiting its reply; cancelled when that reply arrives malformed."""

    def __init__(self) -> None:
        self.scope = anyio.CancelScope()
        self.malformed: str | None = None


@dataclass(eq=False)
class _Connection:
    """One attempt to run an upstream; owned by exactly one supervisor task."""

    scope: anyio.CancelScope  # carries the startup deadline until the server is ready
    launch: Launch
    reason: StartReason = "call"
    launched_at: float = field(default_factory=time.perf_counter)
    ready_at: float = 0.0
    ready: anyio.Event = field(default_factory=anyio.Event)  # set once started *or* failed
    wake: anyio.Event = field(default_factory=anyio.Event)  # stop requested or transport lost
    done: anyio.Event = field(default_factory=anyio.Event)  # fully torn down
    session: ClientSession | None = None
    error: str | None = None  # startup failure, shared by every waiter
    stopping: bool = False
    lost: bool = False
    logs_stderr: bool = False
    in_flight: int = 0
    calls: int = 0
    refreshing: int = 0  # list_changed refreshes in progress
    index_lock: anyio.Lock = field(default_factory=anyio.Lock)
    stop_reason: StopReason | None = None
    tools_fetched_at: float = -math.inf
    skills_lock: anyio.Lock = field(default_factory=anyio.Lock)
    skills_listed_at: float = -math.inf  # last skills/list attempt
    auth_status: int | None = None  # HTTP 401/403 seen from a remote upstream
    calls_waiting: list[_CallWaiter] = field(default_factory=list)  # tools/call requests awaiting replies

    @property
    def usable(self) -> bool:
        return not (self.stopping or self.lost or self.done.is_set())

    def request_stop(self, reason: StopReason = "manual") -> None:
        if not self.stopping:
            self.stop_reason = reason
        self.stopping = True
        self.wake.set()
        if not self.ready.is_set():
            self.scope.cancel()  # abort a start in progress


@dataclass(eq=False)
class _Upstream:
    spec: ServerSpec
    conn: _Connection | None = None
    last_used: float = 0.0
    last_error: str | None = None  # why the last start failed or the last session died
    start_failed: bool = False
    failures: int = 0  # consecutive failed starts
    breaker_until: float | None = None  # monotonic end of the open breaker's cooldown (None = closed)
    skills_retry_at: float = 0.0  # no skills/list before this: it timed out (inf: it killed the server)


class UpstreamManager:
    """Starts upstream servers on first use, shares their sessions and stops idle ones."""

    def __init__(
        self,
        config: Config,
        catalog: Catalog,
        *,
        log_dir: Path | None = None,
        on_tools_changed: Callable[[str], Awaitable[None]] | None = None,
        events: EventLog | None = None,
    ) -> None:
        self._config = config
        self._catalog = catalog
        self._log_dir = log_dir if log_dir is not None else state_home() / "logs"
        self._on_tools_changed = on_tools_changed
        self._events = events if events is not None else EventLog.disabled()
        self._upstreams = {spec.name: _Upstream(spec) for spec in config.enabled_servers()}
        self._tg: TaskGroup | None = None
        self.advertise_elicitation = False  # applies to sessions started from now on
        self.elicitation_handler: ElicitationHandler | None = None

    async def __aenter__(self) -> Self:
        self._tg = anyio.create_task_group()
        await self._tg.__aenter__()
        self._tg.start_soon(self._reap_idle)
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._tg is not None, "UpstreamManager was not entered"
        try:
            with anyio.CancelScope(shield=True):
                await self.stop_all(reason="shutdown")
        finally:
            self._tg.cancel_scope.cancel()
            tg, self._tg = self._tg, None
            await tg.__aexit__(None, None, None)

    # ------------------------------------------------------------------ public API

    def status(self, server: str) -> Status:
        """Current lifecycle state of ``server``."""
        up = self._upstream(server)
        conn = up.conn
        if conn is not None and conn.usable:
            return "running" if conn.ready.is_set() else "starting"
        return "failed" if up.start_failed else "stopped"  # a crashed session just restarts on use

    def last_error(self, server: str) -> str | None:
        """Why the last start failed or the last session died, if it did."""
        return self._upstream(server).last_error

    def running(self) -> list[str]:
        """Names of servers with a live, initialized session."""
        return [name for name in self._upstreams if self.status(name) == "running"]

    def breaker(self, server: str) -> float | None:
        """Seconds until an open circuit breaker lets a start through again; None when closed or half-open."""
        until = self._upstream(server).breaker_until
        if until is None:
            return None
        remaining = until - time.perf_counter()
        return remaining if remaining > 0 else None

    def start_background(self, func: Callable[[], Awaitable[Any]], *, name: str | None = None) -> None:
        """Run ``func`` in the manager's task group (cancelled when the manager exits)."""
        if self._tg is None:
            raise RuntimeError("UpstreamManager must be entered (async with) before use")
        self._tg.start_soon(func, name=name)

    async def ensure_started(self, server: str, *, reason: StartReason = "call") -> None:
        """Connect to ``server`` unless already connected; concurrent callers share one start."""
        await self._acquire(self._upstream(server), reason)

    async def list_tools(
        self, server: str, *, refresh: bool = False, reason: StartReason = "describe"
    ) -> list[ToolEntry]:
        """Allowed tools of ``server``: from the fresh cache, else by starting and indexing it.

        ``reason`` is recorded in the event log if this starts the server.
        """
        up = self._upstream(server)
        cached = self._catalog.get(server)
        if not refresh and cached is not None and self._catalog.is_fresh(up.spec):
            return [t for t in cached.tools if up.spec.tool_allowed(t.name)]
        requested_at = time.perf_counter()
        conn = await self._acquire(up, reason)
        if conn.tools_fetched_at < requested_at:  # not already indexed by a start during this call
            conn.in_flight += 1  # keeps the idle reaper and max_running eviction away
            try:
                await self._index(up, conn)
                await self._index_skills(up, conn)
            except MCPError as exc:
                raise UpstreamError(f"Listing the tools of {server!r} failed: {exc.error.message}") from None
            finally:
                conn.in_flight -= 1
        up.last_used = time.perf_counter()
        cached = self._catalog.get(server)
        return [t for t in cached.tools if up.spec.tool_allowed(t.name)] if cached else []

    async def refresh_tools(self, server: str, *, timeout: float = RELIST_TIMEOUT) -> None:
        """Re-list a *running* server's tools (dynamic tool sets); bounded, and never raises.

        A changed tool set is cached, logged as ``tools_changed`` and reported to ``on_tools_changed``.
        """
        up = self._upstream(server)
        conn = up.conn
        if conn is None or not conn.usable or not conn.ready.is_set():
            return
        conn.in_flight += 1
        try:
            with anyio.move_on_after(timeout):
                diff = await self._index(up, conn)
                if diff.changed and self._on_tools_changed is not None:
                    await self._on_tools_changed(server)
        except Exception:
            logger.info("re-listing the tools of %s failed", server, exc_info=True)
        finally:
            conn.in_flight -= 1

    async def settle_tools(self, server: str, *, timeout: float = RELIST_TIMEOUT) -> None:
        """Wait (bounded) for refreshes triggered by a ``tools/list_changed`` the server just sent."""
        conn = self._upstream(server).conn
        if conn is None:
            return
        await anyio.lowlevel.checkpoint()  # let a notification received with the result start its refresh
        with anyio.move_on_after(timeout):
            while conn.refreshing:
                await anyio.sleep(SETTLE_POLL_INTERVAL)

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: dict[str, Any] | None,
        *,
        progress_callback: ProgressFnT | None = None,
    ) -> types.CallToolResult:
        """Proxy one ``tools/call`` to ``server``, starting it if needed.

        A session found dead before sending is restarted transparently (by ``_acquire``);
        a connection lost after the request went out is reported, never retried.
        ``progress_callback`` receives the upstream's progress notifications for this call.
        """
        up = self._upstream(server)
        if not up.spec.tool_allowed(tool):
            raise UpstreamError(
                f"Tool {tool!r} of server {server!r} is blocked by the switchboard config "
                "(allow_tools/deny_tools); it cannot be called.",
                "denied",
            )
        conn = await self._acquire(up, "call")
        assert conn.session is not None
        timeout = self._config.effective(up.spec, "call_timeout")
        conn.in_flight += 1
        conn.calls += 1
        up.last_used = time.perf_counter()
        waiter = _CallWaiter()
        conn.calls_waiting.append(waiter)
        try:
            with waiter.scope:
                return await conn.session.call_tool(
                    tool, arguments, read_timeout_seconds=timeout, progress_callback=progress_callback
                )
            raise UpstreamError(
                f"Server {server!r} sent a malformed reply to {tool!r}, so its result was lost "
                f"({waiter.malformed}). The server is still running; retry or report the bug to its author.",
                "malformed_response",
            )
        except MCPError as exc:
            if exc.error.code == types.REQUEST_TIMEOUT:
                raise UpstreamError(await self._timeout_message(up, conn, tool, timeout), "timeout") from None
            # The error code alone cannot tell a dead transport from a server's own error:
            # CONNECTION_CLOSED (-32000) is also the first "server error" code of JSON-RPC.
            if conn.lost:
                raise UpstreamError(
                    f"Server {server!r} closed the connection while running {tool!r} (it probably crashed); "
                    f"it will be restarted on the next call.{self._stderr_tail(server)}",
                    "crash",
                ) from None
            if conn.stopping:
                raise UpstreamError(
                    f"Server {server!r} was stopped while running {tool!r}; the call may not have completed."
                ) from None
            raise UpstreamError(
                f"Server {server!r} rejected the call to {tool!r}: {exc.error.message}{_auth_hint(up.spec, conn)}",
                "rejected",
            ) from None
        except (RuntimeError, ValueError) as exc:  # unsupported result shape (e.g. input required)
            raise UpstreamError(f"Calling {tool!r} on server {server!r} failed: {exc}") from None
        finally:
            conn.calls_waiting.remove(waiter)
            conn.in_flight -= 1
            up.last_used = time.perf_counter()

    async def read_resource(self, server: str, uri: str, *, reason: StartReason = "call") -> types.ReadResourceResult:
        """Proxy one ``resources/read`` to ``server``, starting it if needed."""
        return await self._request(
            server, f"reading {uri!r}", lambda session: session.read_resource(uri), reason=reason
        )

    async def get_skill_if_running(self, server: str, uri: str) -> dict[str, Any] | None:
        """The upstream's live ``skills/get`` entry for ``uri`` when ``server`` is running and serves
        skills; None when only the cached entry is available (never starts the server).

        The catalog follows the answer. Raises ``UpstreamError`` when the upstream says it does not
        serve that skill (any more).
        """
        up = self._upstreams.get(server)
        conn = self._skills_connection(up)
        if up is None or conn is None or conn.session is None:
            return None
        conn.in_flight += 1
        try:
            with anyio.fail_after(SKILLS_LIST_TIMEOUT):
                result = await _raw_request(conn.session, "skills/get", {"uri": uri})
            skill = result.get("skill")
            if (why := check_upstream_entry(skill)) is not None or skill["uri"] != uri:
                logger.warning("live skills/get %s on %s ignored: %s", uri, server, why or "another skill's entry")
                return None
        except MCPError as exc:
            if exc.error.code != types.INVALID_PARAMS:
                logger.info("live skills/get %s on %s failed; serving the cached entry", uri, server, exc_info=True)
                return None
            skill = None  # gone
        except Exception:
            logger.info("live skills/get %s on %s failed; serving the cached entry", uri, server, exc_info=True)
            return None
        finally:
            conn.in_flight -= 1

        def merge(skills: list[dict]) -> list[dict]:  # this entry replaced (or dropped), the others kept
            merged = (skill if entry.get("uri") == uri else entry for entry in skills)
            return [entry for entry in merged if entry is not None]

        cached = self._cached_skills(up)
        if merge(cached) != cached:
            await self._persist(self._catalog.update_skills, server, up.spec.fingerprint(), merge)
        if skill is None:
            raise UpstreamError(f"Server {server!r} does not serve the skill {uri!r} any more.", "rejected")
        return skill

    async def refresh_skills(self, server: str) -> None:
        """Re-list a *running* server's skills into the catalog; bounded, never raises, never starts it."""
        up = self._upstreams.get(server)
        if up is not None and (conn := self._skills_connection(up)) is not None:
            conn.in_flight += 1
            try:
                await self._index_skills(up, conn)
            finally:
                conn.in_flight -= 1

    def refresh_stale_skills(self) -> None:
        """Re-list, in the background, the skills of running servers last listed over a TTL ago."""
        for name, up in self._upstreams.items():
            conn = self._skills_connection(up)
            if conn is not None and time.perf_counter() - conn.skills_listed_at > SKILL_TTL_MS / 1000:
                conn.skills_listed_at = time.perf_counter()  # now, so that nobody else starts one, too
                self.start_background(functools.partial(self.refresh_skills, name), name=f"skills of {name}")

    @staticmethod
    def _skills_connection(up: _Upstream | None) -> _Connection | None:
        """The ready connection of an upstream that offers skills, else None."""
        conn = up.conn if up is not None else None
        if conn is None or not conn.usable or not conn.ready.is_set() or conn.session is None:
            return None
        return conn if _offers_skills(conn.session) else None

    def _cached_skills(self, up: _Upstream) -> list[dict[str, Any]]:
        cached = self._catalog.get(up.spec.name)
        return list(cached.skills or []) if cached is not None and cached.fingerprint == up.spec.fingerprint() else []

    async def get_prompt(
        self, server: str, prompt: str, arguments: dict[str, str] | None = None
    ) -> types.GetPromptResult:
        """Proxy one ``prompts/get`` to ``server``, starting it if needed."""
        return await self._request(
            server, f"getting prompt {prompt!r}", lambda session: session.get_prompt(prompt, arguments)
        )

    async def _request(
        self,
        server: str,
        what: str,
        send: Callable[[ClientSession], Awaitable[Any]],
        *,
        reason: StartReason = "call",
    ) -> Any:
        """Send one non-tool request on ``server``'s session, with call_timeout and readable errors."""
        up = self._upstream(server)
        conn = await self._acquire(up, reason)
        assert conn.session is not None
        timeout = self._config.effective(up.spec, "call_timeout")
        conn.in_flight += 1
        up.last_used = time.perf_counter()
        try:
            with anyio.fail_after(timeout):
                return await send(conn.session)
        except TimeoutError:
            raise UpstreamError(f"Server {server!r} timed out after {timeout:g}s {what}.", "timeout") from None
        except MCPError as exc:
            if exc.error.code == types.REQUEST_TIMEOUT:
                raise UpstreamError(f"Server {server!r} timed out after {timeout:g}s {what}.", "timeout") from None
            if conn.lost:
                raise UpstreamError(f"Server {server!r} closed the connection while {what}.", "crash") from None
            raise UpstreamError(f"Server {server!r} rejected {what}: {exc.error.message}", "rejected") from None
        except (RuntimeError, ValueError) as exc:
            raise UpstreamError(f"Server {server!r} failed {what}: {exc}") from None
        finally:
            conn.in_flight -= 1
            up.last_used = time.perf_counter()

    async def stop(self, server: str, *, reason: StopReason = "manual") -> None:
        """Stop ``server`` (no-op when not running) and wait until it is torn down."""
        conn = self._upstream(server).conn
        if conn is not None:
            conn.request_stop(reason)
            await conn.done.wait()

    async def apply_config(self, config: Config) -> list[str]:
        """Switch to a reloaded config; returns the servers whose running upstream was stopped.

        New servers become startable; removed (or disabled) servers are stopped and forgotten;
        a server whose launch changed (command/args/env/url/headers, allow/deny lists) is
        stopped and starts again with the new spec on next use; other changes (description,
        timeouts, ...) apply in place. Settings apply from the next use on.
        """
        self._config = config
        wanted = {spec.name: spec for spec in config.enabled_servers()}
        stopping: list[tuple[str, _Connection]] = []
        for name in [n for n in self._upstreams if n not in wanted]:
            up = self._upstreams.pop(name)  # first, so no new call can start it again
            if up.conn is not None:
                stopping.append((name, up.conn))
        for name, spec in wanted.items():
            up = self._upstreams.get(name)
            if up is None:
                self._upstreams[name] = _Upstream(spec)
                continue
            if spec == up.spec:
                continue
            relaunch = _launch_key(spec) != _launch_key(up.spec)
            up.spec = spec
            if relaunch:  # a new launch: earlier start failures say nothing about it
                up.failures, up.breaker_until, up.start_failed, up.last_error = 0, None, False, None
                up.skills_retry_at = 0.0
                if up.conn is not None:
                    stopping.append((name, up.conn))
        for name, conn in stopping:
            logger.info("config changed: stopping %s", name)
            conn.request_stop("config")
        for _name, conn in stopping:
            await conn.done.wait()
        return [name for name, _conn in stopping]

    async def stop_all(self, *, reason: StopReason = "manual") -> None:
        """Stop every upstream concurrently."""
        async with anyio.create_task_group() as tg:
            for name, up in self._upstreams.items():
                if up.conn is not None:
                    tg.start_soon(functools.partial(self.stop, name, reason=reason))

    # ------------------------------------------------------------------ lifecycle

    def _upstream(self, server: str) -> _Upstream:
        up = self._upstreams.get(server)
        if up is not None:
            return up
        valid = ", ".join(self._upstreams) or "(none configured)"
        reason = (
            "is disabled in the switchboard config" if server in self._config.servers else "is not a configured server"
        )
        raise UpstreamError(f"{server!r} {reason}. Available servers: {valid}", "unknown_tool")

    async def _acquire(self, up: _Upstream, reason: StartReason) -> _Connection:
        """Return a ready connection, launching one if needed (never two at once).

        A connection stopped or lost while this caller waited (idle reaper, max_running
        eviction) is relaunched once: nothing has been sent on it yet.
        """
        for _ in range(2):
            while (conn := up.conn) is not None and not conn.usable:
                await conn.done.wait()  # let a dying instance finish tearing down, then re-check
            if conn is None:
                self._check_breaker(up)
                conn = self._launch(up, reason)  # no await since the check above: callers cannot race here
                if (launches := _launches.get()) is not None:
                    launches.append(conn.launch)
            await conn.ready.wait()
            if conn.error is not None:
                raise UpstreamError(conn.error, "start_failed")
            if conn.usable:
                return conn
        detail = f" {up.last_error}" if up.last_error else ""
        raise UpstreamError(f"Server {up.spec.name!r} stopped again right after starting.{detail}", "start_failed")

    def _check_breaker(self, up: _Upstream) -> None:
        """Fail fast while ``up``'s breaker is open; after the cooldown one start may proceed."""
        if (remaining := self.breaker(up.spec.name)) is None:
            return
        detail = f" Last error: {up.last_error}" if up.last_error else ""
        raise UpstreamError(
            f"Server {up.spec.name!r} is paused after {up.failures} failed starts in a row; "
            f"the switchboard retries it in {math.ceil(remaining)}s.{detail}",
            "breaker_open",
        )

    def _start_failed(self, up: _Upstream, error: str) -> None:
        """Count a failed start; open (or re-open, when half-open) the breaker at the threshold."""
        up.failures += 1
        settings = self._config.settings
        threshold, cooldown = settings.breaker_failures, settings.breaker_cooldown
        if threshold <= 0 or up.failures < threshold:
            return
        up.breaker_until = time.perf_counter() + cooldown
        logger.warning("circuit breaker of %s open for %gs after %d failed starts", up.spec.name, cooldown, up.failures)
        self._events.emit(
            "breaker_open",
            server=up.spec.name,
            failures=up.failures,
            cooldown_s=cooldown,
            error=clip(scrub_text(error), MAX_ERROR_CHARS),
        )

    def _start_succeeded(self, up: _Upstream) -> None:
        was_open = up.breaker_until is not None
        up.failures, up.breaker_until = 0, None
        if was_open:
            logger.info("circuit breaker of %s closed", up.spec.name)
            self._events.emit("breaker_close", server=up.spec.name)

    def _launch(self, up: _Upstream, reason: StartReason) -> _Connection:
        if self._tg is None:
            raise RuntimeError("UpstreamManager must be entered (async with) before use")
        timeout = self._config.effective(up.spec, "startup_timeout")
        conn = _Connection(
            scope=anyio.CancelScope(deadline=anyio.current_time() + timeout),
            launch=Launch(up.spec.name),
            reason=reason,
        )
        up.conn = conn
        self._tg.start_soon(self._supervise, up, conn)
        return conn

    async def _supervise(self, up: _Upstream, conn: _Connection) -> None:
        """Own one connection from launch to teardown and record how it ended."""
        name = up.spec.name
        failure: str | None = None
        try:
            with conn.scope:
                await self._make_room(up)
                await self._run(up, conn)
            if conn.scope.cancelled_caught and not conn.ready.is_set() and not conn.stopping:
                failure = f"timed out after {self._config.effective(up.spec, 'startup_timeout'):g}s while starting"
        except Exception as exc:
            failure = _describe(exc)
            logger.debug("upstream %s failed", name, exc_info=True)
        finally:
            start_error: str | None = None
            try:
                tail = self._stderr_tail(name) if conn.logs_stderr else ""
                if conn.ready.is_set():
                    crashed = not conn.stopping and (conn.lost or failure is not None)
                    detail = f": {failure}" if failure else ""
                    if crashed:
                        up.last_error = f"Server {name!r} exited unexpectedly{detail}.{tail}"
                elif conn.stopping:
                    conn.error = f"Server {name!r} was stopped while it was starting."
                    up.last_error, up.start_failed = None, False
                else:
                    reason = f"{failure or 'unknown error'}{_auth_hint(up.spec, conn)}"
                    conn.error = start_error = f"Server {name!r} failed to start: {reason}{tail}"
                    up.last_error, up.start_failed = conn.error, True
            finally:  # whatever happened above, waiters must be released
                if up.conn is conn:
                    up.conn = None
                was_ready = conn.ready.is_set()
                conn.ready.set()
                conn.done.set()
            if was_ready:
                self._events.emit(
                    "upstream_stop",
                    server=name,
                    reason=conn.stop_reason if conn.stopping and conn.stop_reason else "crash",
                    uptime_s=round(time.perf_counter() - conn.ready_at, 3),
                    calls=conn.calls,
                )
            if start_error is not None:
                self._events.emit(
                    "upstream_start_failed",
                    server=name,
                    startup_ms=_ms_since(conn.launched_at),
                    error=clip(scrub_text(start_error), MAX_ERROR_CHARS),
                )
                self._start_failed(up, start_error)
                await self._persist(self._catalog.record_error, name, up.spec.fingerprint(), start_error)

    async def _run(self, up: _Upstream, conn: _Connection) -> None:
        """Connect, initialize, index, signal readiness, then park until stop or transport loss."""
        try:
            spec = up.spec.resolved()
        except ConfigError as exc:
            raise UpstreamError(str(exc)) from None
        async with AsyncExitStack() as stack:
            errlog = None
            if spec.transport == "stdio":
                errlog = stack.enter_context(self._open_log(spec))
                conn.logs_stderr = True
            read_timeout = self._http_read_timeout(spec)
            read_stream, write_stream = await stack.enter_async_context(
                _open_transport(spec, errlog, conn, read_timeout)
            )
            tg = await stack.enter_async_context(anyio.create_task_group())
            stack.callback(tg.cancel_scope.cancel)  # runs before the group is joined
            session_read = _watch_for_eof(tg, read_stream, conn)

            async def on_message(message: IncomingMessage) -> None:
                if isinstance(message, types.ToolListChangedNotification) and conn.ready.is_set():
                    await self._on_list_changed(up, conn)

            async def on_elicit(
                context: ClientRequestContext, params: types.ElicitRequestParams
            ) -> types.ElicitResult | types.ErrorData:
                handler = self.elicitation_handler
                if handler is None:
                    return types.ErrorData(code=types.INVALID_REQUEST, message="Elicitation not supported")
                return await handler(spec.name, params)

            session = await stack.enter_async_context(
                _PassthroughSession(
                    session_read,
                    write_stream,
                    message_handler=on_message,
                    elicitation_callback=on_elicit,
                    client_info=CLIENT_INFO,
                    advertise_elicitation=self.advertise_elicitation,
                )
            )
            await session.initialize()
            conn.session = session
            diff = await self._index(up, conn)
            await self._index_skills(up, conn)
            conn.scope.deadline = math.inf
            conn.ready_at = up.last_used = time.perf_counter()  # idle time counts from readiness, not from launch
            conn.launch.startup_ms = _ms_since(conn.launched_at)
            up.last_error, up.start_failed = None, False
            self._start_succeeded(up)
            conn.ready.set()
            self._events.emit(
                "upstream_start",
                server=spec.name,
                transport=spec.transport,
                startup_ms=conn.launch.startup_ms,
                tool_count=diff.count,
                reason=conn.reason,
            )
            await conn.wake.wait()

    def _http_read_timeout(self, spec: ServerSpec) -> float:
        """Read timeout for http/sse streams: longer than any call, and than an idle SSE stream lives."""
        call = self._config.effective(spec, "call_timeout")
        idle = self._config.effective(spec, "idle_timeout")
        return max(MIN_HTTP_READ_TIMEOUT, call + 30, idle + 30)

    def _open_log(self, spec: ServerSpec) -> TextIO:
        """Open ``<log_dir>/<server>.log`` for appending child stderr, with a start banner."""
        self._log_dir.mkdir(parents=True, exist_ok=True)
        path = self._log_path(spec.name)
        if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
            with suppress(OSError):  # e.g. still held open by a lingering process
                path.replace(path.with_suffix(".log.1"))
        log = path.open("a", encoding="utf-8", errors="replace")
        command = " ".join([spec.command or "", *spec.args])
        log.write(f"{_banner(spec.name)} {datetime.now().isoformat(timespec='seconds')}: {command}\n")
        log.flush()
        return log

    def _log_path(self, server: str) -> Path:
        return self._log_dir / f"{server}.log"

    def _stderr_tail(self, server: str) -> str:
        """Last stderr lines of the server's most recent run, formatted for an error message."""
        path = self._log_path(server)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        run = text.rsplit(_banner(server), 1)[-1].splitlines()[1:]
        lines = [line for line in run if line.strip()][-STDERR_TAIL_LINES:]
        if not lines:
            return ""
        return f"\nLast stderr lines ({path}):\n" + "\n".join(lines)

    async def _make_room(self, up: _Upstream) -> None:
        """Enforce ``max_running`` by stopping the least-recently-used idle upstream."""
        others = [u for u in self._upstreams.values() if u is not up and u.conn is not None and u.conn.usable]
        if len(others) < self._config.settings.max_running:
            return
        idle = [
            u for u in others if u.conn and u.conn.ready.is_set() and not u.conn.in_flight and not u.spec.keep_alive
        ]
        if not idle:
            logger.warning("max_running reached but no idle upstream to evict; starting %s anyway", up.spec.name)
            return
        victim = min(idle, key=lambda u: u.last_used)
        logger.info("evicting %s to stay within max_running", victim.spec.name)
        await self.stop(victim.spec.name, reason="evicted")

    async def _reap_idle(self) -> None:
        """Periodically stop upstreams idle for longer than their idle_timeout (0 = never).

        Timeouts are re-read every pass, so a reloaded config applies.
        """
        while True:
            timeouts = {name: self._config.effective(up.spec, "idle_timeout") for name, up in self._upstreams.items()}
            shortest = min((t for t in timeouts.values() if t > 0), default=MAX_REAP_INTERVAL * 4)
            await anyio.sleep(max(MIN_REAP_INTERVAL, min(MAX_REAP_INTERVAL, shortest / 4)))
            now = time.perf_counter()
            for name, up in list(self._upstreams.items()):
                conn, idle_timeout = up.conn, timeouts.get(name, self._config.effective(up.spec, "idle_timeout"))
                if (
                    conn is not None
                    and conn.usable
                    and conn.ready.is_set()
                    and not conn.in_flight
                    and not up.spec.keep_alive
                    and idle_timeout > 0
                    and now - up.last_used > idle_timeout
                ):
                    logger.info("stopping idle upstream %s", name)
                    conn.request_stop("idle")

    # ------------------------------------------------------------------ tools

    async def _index(self, up: _Upstream, conn: _Connection) -> ToolDiff:
        """Page through tools/list and store the allowed tools (plus instructions) in the catalog.

        A change against the previously cached tool set (same fingerprint) is logged as
        ``tools_changed``. Passes over one connection run one at a time.
        """
        session = conn.session
        assert session is not None
        name, fingerprint = up.spec.name, up.spec.fingerprint()
        async with conn.index_lock:
            started = time.perf_counter()
            tools: list[types.Tool] = []
            cursor: str | None = None
            while True:
                params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
                page = await session.list_tools(params=params)
                tools.extend(page.tools)
                cursor = page.next_cursor
                if not cursor:
                    break
            entries = [_to_entry(name, t) for t in tools if up.spec.tool_allowed(t.name)]
            extras = await _list_extras(name, session)
            previous = self._catalog.get(name)
            before = (
                [t.name for t in previous.tools]
                if previous is not None and previous.indexed_at > 0 and previous.fingerprint == fingerprint
                else None
            )
            info = session.server_info
            at_start = not conn.ready.is_set()  # the start's own pass: these are the server's base tools
            await self._persist(
                lambda: self._catalog.update(
                    name,
                    fingerprint,
                    entries,
                    instructions=session.instructions,
                    server_info={"name": info.name, "version": info.version} if info else None,
                    at_start=at_start,
                    **extras,
                )
            )
            conn.tools_fetched_at = started
        after = [e.name for e in entries]
        diff = ToolDiff(len(entries), [], [])
        if before is not None:
            diff = ToolDiff(len(entries), [n for n in after if n not in before], [n for n in before if n not in after])
        if diff.changed:
            self._events.emit(
                "tools_changed", server=name, tool_count=diff.count, added=diff.added, removed=diff.removed
            )
        return diff

    async def _index_skills(self, up: _Upstream, conn: _Connection) -> None:
        """List the upstream's skills into the catalog. Bounded and never raises: the tools, which are
        cached by now, matter more.

        Skipped with ``serve_skills = false``. An upstream that does not answer in time is left alone
        for ``SKILLS_RETRY`` seconds; one that died from the request is not asked again (its restart,
        by ``_acquire``, then succeeds).
        """
        session = conn.session
        assert session is not None
        if not self._config.settings.serve_skills:
            return
        name, fingerprint = up.spec.name, up.spec.fingerprint()
        async with conn.skills_lock:
            started = time.perf_counter()
            skills: list[dict[str, Any]] = []
            offered = _offers_skills(session)
            if offered:
                if started < up.skills_retry_at:
                    return
                conn.skills_listed_at = started
                limit = SKILLS_LIST_TIMEOUT
                if not conn.ready.is_set():  # leave the start enough of its startup_timeout
                    limit = min(limit, max(0.0, conn.scope.deadline - anyio.current_time()) / 2)
                try:
                    with anyio.fail_after(limit):
                        skills = usable_upstream_skills(name, await _list_skills(session))
                except Exception as exc:
                    if isinstance(exc, TimeoutError):
                        up.skills_retry_at = started + SKILLS_RETRY
                    elif conn.lost:
                        up.skills_retry_at = math.inf
                    logger.warning("listing the skills of %s failed: %s", name, _describe(exc))
                    return
            cached = self._catalog.get(name)
            before = cached.skills if cached is not None and cached.fingerprint == fingerprint else None
            if skills == before or not (skills or before or offered):
                return
            await self._persist(self._catalog.update_skills, name, fingerprint, lambda _old: skills)
        names = [s["frontmatter"]["name"] for s in skills]
        if skills or before:
            self._events.emit("skills_indexed", server=name, skill_count=len(skills), skills=names[:50])

    async def _persist(self, write: Callable[..., None], *args: Any) -> None:
        """Run a catalog write on a worker thread; a failure is logged, never raised.

        Catalog writes keep their change in memory even when the file cannot be written.
        Shielded, so a write that started always completes (also during teardown).
        """
        with anyio.CancelScope(shield=True):
            try:
                await anyio.to_thread.run_sync(write, *args)
            except Exception:
                logger.warning("could not write the tool catalog %s", self._catalog.path, exc_info=True)

    async def _on_list_changed(self, up: _Upstream, conn: _Connection) -> None:
        conn.refreshing += 1  # before the first await, so settle_tools sees it right away
        try:
            await self._index(up, conn)
            if self._on_tools_changed is not None:
                await self._on_tools_changed(up.spec.name)
        except Exception:
            logger.exception("refreshing tools of %s after list_changed failed", up.spec.name)
        finally:
            conn.refreshing -= 1

    async def _timeout_message(self, up: _Upstream, conn: _Connection, tool: str, timeout: float) -> str:
        """Explain a call timeout; shut the upstream down if it no longer answers pings."""
        message = f"Calling {tool!r} on server {up.spec.name!r} timed out after {timeout:g}s."
        assert conn.session is not None
        try:
            with anyio.fail_after(WEDGE_PING_TIMEOUT):
                await conn.session.send_ping()
        except (TimeoutError, MCPError):
            conn.request_stop("timeout")
            return f"{message} The server stopped responding and was shut down; it will restart on next use."
        return message


async def _list_pages(fetch: Callable[[types.PaginatedRequestParams | None], Awaitable[Any]], field: str) -> list[Any]:
    """Every item of a paginated list request."""
    items: list[Any] = []
    cursor: str | None = None
    while True:
        page = await fetch(types.PaginatedRequestParams(cursor=cursor) if cursor else None)
        items.extend(getattr(page, field))
        cursor = page.next_cursor
        if not cursor:
            return items


def _compact(model: Any, fields: dict[str, str]) -> dict[str, Any]:
    """``{json name: value}`` of the given attributes, leaving out None."""
    return {key: value for key, attr in fields.items() if (value := getattr(model, attr, None)) is not None}


def _offers_skills(session: ClientSession) -> bool:
    """The upstream declared io.modelcontextprotocol/skills (``extensions``, or ``experimental`` as
    some handshake-era servers do)."""
    caps = session.server_capabilities
    if caps is None:
        return False
    return SKILLS_EXTENSION in (caps.extensions or {}) or SKILLS_EXTENSION in (caps.experimental or {})


async def _raw_request(session: ClientSession, method: str, params: dict[str, Any] | None) -> dict[str, Any]:
    """An extension request the SDK has no typed method for; returns the raw result dict."""
    request = _RawRequest(method=method, params=params)  # a plain Request would drop unknown params
    return await session.send_request(request, _RAW_RESULT)


async def _list_skills(session: ClientSession) -> list[Any]:
    """Every entry of an upstream's paginated ``skills/list`` (unchecked)."""
    skills: list[Any] = []
    cursor: str | None = None
    for _ in range(MAX_SKILL_PAGES):
        page = await _raw_request(session, "skills/list", {"cursor": cursor} if cursor else None)
        items = page.get("skills")
        if not isinstance(items, list):
            raise ValueError("skills/list result has no 'skills' list")
        skills.extend(items)
        cursor = page.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            return skills
    logger.warning("skills/list kept paging past %d pages; using what was listed", MAX_SKILL_PAGES)
    return skills


async def _list_extras(server: str, session: ClientSession) -> dict[str, list[dict[str, Any]] | None]:
    """Resources, resource templates and prompts of an upstream that advertises them (None otherwise).

    A failing listing is logged and left unknown (None): tools matter more.
    """
    caps = session.server_capabilities
    extras: dict[str, list[dict[str, Any]] | None] = {"resources": None, "resource_templates": None, "prompts": None}
    if caps is not None and caps.resources is not None:
        try:
            resources = await _list_pages(lambda p: session.list_resources(params=p), "resources")
            extras["resources"] = [
                _compact(r, {"uri": "uri", "name": "name", "description": "description", "mimeType": "mime_type"})
                for r in resources
            ]
        except Exception:
            logger.info("listing the resources of %s failed", server, exc_info=True)
        try:
            templates = await _list_pages(lambda p: session.list_resource_templates(params=p), "resource_templates")
            extras["resource_templates"] = [
                _compact(t, {"uriTemplate": "uri_template", "name": "name", "description": "description"})
                for t in templates
            ]
        except MCPError:
            extras["resource_templates"] = []  # templates are optional for a resources server
        except Exception:
            logger.info("listing the resource templates of %s failed", server, exc_info=True)
    if caps is not None and caps.prompts is not None:
        try:
            prompts = await _list_pages(lambda p: session.list_prompts(params=p), "prompts")
            extras["prompts"] = [
                {
                    **_compact(p, {"name": "name", "description": "description"}),
                    "arguments": [
                        _compact(a, {"name": "name", "description": "description", "required": "required"})
                        for a in p.arguments or []
                    ],
                }
                for p in prompts
            ]
        except Exception:
            logger.info("listing the prompts of %s failed", server, exc_info=True)
    return extras


# --- POSIX process groups ---------------------------------------------------------------
# The SDK's stdio transport closes stdin, waits for the server to exit and kills the
# server's process group only if it is still running after the grace period. A server that
# exits cleanly on stdin close (most do) therefore leaves its own children running (e.g. a
# worker or browser it spawned). The gateway starts each stdio upstream itself as a session
# leader (``start_new_session``: pid == pgid), records the pid, and signals that group when
# the transport has closed. The spawn function is looked up by the SDK at call time, so it is
# replaced once, at import; without the hook (an SDK that spawns differently) the pid list stays
# empty and the gateway falls back to the SDK's own cleanup.

_spawned_pids: ContextVar[list[int] | None] = ContextVar("switchboard_spawned_pids", default=None)


def _install_posix_spawn_hook() -> None:
    if sys.platform == "win32":
        return
    original = getattr(_sdk_stdio, "_create_platform_compatible_process", None)
    if original is None or getattr(original, "_switchboard_hook", False):
        return

    async def create_process(
        command: str,
        args: list[str],
        env: dict[str, str] | None = None,
        errlog: TextIO = sys.stderr,
        cwd: Path | str | None = None,
        **extra: Any,
    ) -> Any:
        if extra:  # an SDK with a different spawn signature: keep its behaviour
            process = await original(command, args, env=env, errlog=errlog, cwd=cwd, **extra)
        else:
            process = await anyio.open_process(
                [command, *args], env=env, stderr=errlog, cwd=cwd, start_new_session=True
            )
        pids = _spawned_pids.get()
        if pids is not None:
            pids.append(process.pid)
        return process

    create_process._switchboard_hook = True  # type: ignore[attr-defined]
    _sdk_stdio._create_platform_compatible_process = create_process  # type: ignore[attr-defined]


_install_posix_spawn_hook()


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # zombies or members we may not signal: not proof that the group is gone
    return True


async def _kill_process_groups(pgids: list[int]) -> None:
    """SIGTERM each upstream's process group, SIGKILL what is left after ``GROUP_KILL_GRACE``.

    Runs after the transport closed, shielded so a cancelled stop still cleans up. Only groups
    the gateway created are signalled; its own group never is.
    """
    if sys.platform == "win32":
        return
    own = os.getpgrp()
    targets = [pgid for pgid in pgids if pgid > 1 and pgid != own]
    with anyio.CancelScope(shield=True):
        for pgid in targets:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                continue  # the whole group is already gone
            except PermissionError:
                logger.warning("no permission to signal process group %d of a stopped upstream", pgid)
            with anyio.move_on_after(GROUP_KILL_GRACE):
                while _group_alive(pgid):
                    await anyio.sleep(GROUP_POLL_INTERVAL)
                continue
            logger.info("process group %d outlived SIGTERM by %.0fs; sending SIGKILL", pgid, GROUP_KILL_GRACE)
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGKILL)


@asynccontextmanager
async def _open_transport(
    spec: ServerSpec, errlog: TextIO | None, conn: _Connection, read_timeout: float
) -> AsyncIterator[TransportStreams]:
    """Open the client transport for a resolved spec (stdio needs the stderr log file).

    For http/sse, HTTP 401/403 responses are noted on ``conn`` (the SDK reports them
    without the status), and results are not capped in size: the call timeout bounds them.
    """

    async def note_auth_failure(response: httpx2.Response) -> None:
        if response.status_code in (401, 403):
            conn.auth_status = response.status_code

    def http_client(
        headers: dict[str, str] | None = None, timeout: httpx2.Timeout | None = None, auth: httpx2.Auth | None = None
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            headers=headers,
            timeout=timeout or httpx2.Timeout(HTTP_CONNECT_TIMEOUT, read=read_timeout),
            auth=auth,
            event_hooks={"response": [note_auth_failure]},
        )

    async with AsyncExitStack() as stack:
        match spec.transport:
            case "stdio":
                assert spec.command is not None and errlog is not None
                params = StdioServerParameters(
                    command=spec.command, args=list(spec.args), env={**os.environ, **spec.env}, cwd=spec.cwd
                )
                pgids: list[int] = []
                # Registered first, so it runs after stdio_client has closed the transport.
                stack.push_async_callback(_kill_process_groups, pgids)
                token = _spawned_pids.set(pgids)
                try:
                    streams = await stack.enter_async_context(stdio_client(params, errlog=errlog))
                except OSError as exc:
                    raise UpstreamError(
                        f"could not launch {spec.command!r}: {exc}. Is it installed and on PATH?"
                    ) from None
                finally:
                    _spawned_pids.reset(token)
            case "http":
                assert spec.url is not None
                client = await stack.enter_async_context(http_client(dict(spec.headers)))
                streams = await stack.enter_async_context(
                    streamable_http_client(spec.url, http_client=client, max_sse_event_size=None)
                )
            case "sse":
                assert spec.url is not None
                streams = await stack.enter_async_context(
                    sse_client(
                        spec.url,
                        headers=dict(spec.headers),
                        timeout=HTTP_CONNECT_TIMEOUT,
                        sse_read_timeout=read_timeout,
                        httpx_client_factory=http_client,
                    )
                )
        yield streams


def _watch_for_eof(
    tg: TaskGroup, source: ReadStream[SessionMessage | Exception], conn: _Connection
) -> MemoryObjectReceiveStream[SessionMessage | Exception]:
    """Relay ``source`` to a new stream and mark ``conn`` lost when the transport closes.

    ``lost`` is set before the session can observe the EOF, so a caller that finds the
    session usable knows its request will at least be sent.
    """
    send, receive = anyio.create_memory_object_stream[SessionMessage | Exception](0)

    async def relay() -> None:
        async with send:
            with suppress(anyio.ClosedResourceError, anyio.BrokenResourceError):
                async for item in source:
                    if isinstance(item, Exception):
                        _on_malformed(conn, item)
                    await send.send(item)
        if not conn.stopping:
            conn.lost = True
            conn.wake.set()

    tg.start_soon(relay)
    return receive


def _on_malformed(conn: _Connection, exc: Exception) -> None:
    """A message the SDK cannot parse is dropped, so a call awaiting it would wait for call_timeout.

    The request id is unreadable; only when exactly one tools/call is waiting is it surely
    that call's reply, so fail it now. Otherwise the calls keep their normal timeout.
    """
    detail = str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__
    logger.warning("malformed message from upstream (%d call(s) waiting): %s", len(conn.calls_waiting), detail)
    if len(conn.calls_waiting) == 1:
        waiter = conn.calls_waiting[0]
        waiter.malformed = detail
        waiter.scope.cancel()


def _launch_key(spec: ServerSpec) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """What a running upstream depends on: a change means it must be started again."""
    return spec.fingerprint(), spec.allow_tools, spec.deny_tools


def _to_entry(server: str, tool: types.Tool) -> ToolEntry:
    annotations = (
        tool.annotations.model_dump(by_alias=True, mode="json", exclude_none=True) if tool.annotations else None
    )
    return ToolEntry(
        server=server,
        name=tool.name,
        description=tool.description or "",
        input_schema=tool.input_schema,
        output_schema=tool.output_schema,
        annotations=annotations or None,
        title=tool.title or (tool.annotations.title if tool.annotations else None),
    )


def _auth_hint(spec: ServerSpec, conn: _Connection) -> str:
    """Actionable explanation when a remote upstream answered 401/403, else "".

    Only the URL's origin is named: some services put the API key in the path or query.
    """
    if conn.auth_status is None:
        return ""
    url = urlsplit(spec.url or "")
    host = url.netloc.rpartition("@")[2]  # without user:password@
    origin = f"{url.scheme}://{host}" if host else "the server"
    return (
        f" (HTTP {conn.auth_status} from {origin}: the server requires authentication. Give it a token in the "
        'switchboard config, e.g. headers = { Authorization = "Bearer ${TOKEN}" }, or keep it registered '
        "directly in your client: OAuth logins are not supported by the switchboard.)"
    )


def _ms_since(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)


def _banner(server: str) -> str:
    return f"===== mcp-switchboard: starting {server}"


def _describe(exc: BaseException) -> str:
    """Flatten (possibly grouped) exceptions into one readable line."""
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_describe(e) for e in exc.exceptions)
    if isinstance(exc, MCPError):
        return exc.error.message
    return str(exc) or type(exc).__name__
