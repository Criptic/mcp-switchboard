"""Behavioural tests for UpstreamManager against the real fake stdio server."""

from __future__ import annotations

import http.server
import os
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest

from mcp_switchboard import upstream
from mcp_switchboard.catalog import Catalog, ToolEntry
from mcp_switchboard.config import Config
from mcp_switchboard.upstream import UpstreamError, UpstreamManager

from .conftest import FakeServerCmd, MakeConfig, process_alive

pytestmark = pytest.mark.anyio

ALL_TOOLS = ["add", "bump_tools", "crash", "echo", "slow"]


def lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


async def wait_until(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.05)


def text_of(result: Any) -> str:
    return result.content[0].text


@pytest.fixture
def marker(tmp_path: Path) -> Path:
    return tmp_path / "marker.txt"


@pytest.fixture
def server_table(fake_server_cmd: FakeServerCmd, marker: Path) -> Callable[..., dict[str, Any]]:
    """Build a ``[servers.<name>]`` table for the fake server; extra kwargs are server-table keys."""

    def build(name: str = "fake", *, fake_opts: dict[str, Any] | None = None, **table: Any) -> dict[str, Any]:
        command, args = fake_server_cmd(name, marker_file=marker, **(fake_opts or {}))
        return {"description": f"fake server {name}", "command": command, "args": args, **table}

    return build


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    return Catalog(tmp_path / "cache" / "catalog.json")


@pytest.fixture
def open_manager(tmp_path: Path, catalog: Catalog) -> Callable[..., Any]:
    @asynccontextmanager
    async def opener(config: Config, **kwargs: Any) -> AsyncIterator[UpstreamManager]:
        async with UpstreamManager(config, catalog, log_dir=tmp_path / "logs", **kwargs) as manager:
            yield manager

    return opener


async def test_not_spawned_until_first_use(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, catalog: Catalog, open_manager: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": server_table()})
    spec = config.servers["fake"]
    catalog.update("fake", spec.fingerprint(), [ToolEntry("fake", "echo", "Echo text", {"type": "object"})])
    async with open_manager(config) as manager:
        assert manager.status("fake") == "stopped"
        cached = await manager.list_tools("fake")
        assert [t.name for t in cached] == ["echo"]
        await anyio.sleep(0.2)
        assert lines(marker) == []
        assert manager.running() == []

        result = await manager.call_tool("fake", "echo", {"text": "hi"})
        assert text_of(result) == "hi"
        assert len(lines(marker)) == 1
        assert manager.status("fake") == "running"
        assert manager.running() == ["fake"]
    assert manager.status("fake") == "stopped"
    log = (tmp_path / "logs" / "fake.log").read_text(encoding="utf-8")
    assert "mcp-switchboard: starting fake" in log
    assert "fake: starting" in log


async def test_list_tools_indexes_unindexed_server_with_pagination(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, catalog: Catalog, open_manager: Any
) -> None:
    config = make_config(tmp_path, {"fake": server_table(fake_opts={"page_size": 2})})
    async with open_manager(config) as manager:
        tools = await manager.list_tools("fake")
        assert sorted(t.name for t in tools) == ALL_TOOLS
        echo = next(t for t in tools if t.name == "echo")
        assert echo.title == "Echo" and echo.annotations == {"readOnlyHint": True}
        assert next(t for t in tools if t.name == "add").output_schema is not None
    assert catalog.is_fresh(config.servers["fake"])
    reloaded = Catalog(catalog.path)
    assert sorted(t.name for t in reloaded.get("fake").tools) == ALL_TOOLS


async def test_concurrent_ensure_started_spawns_once(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": server_table(fake_opts={"startup_delay": 0.5})})
    async with open_manager(config) as manager:
        async with anyio.create_task_group() as tg:
            for _ in range(5):
                tg.start_soon(manager.ensure_started, "fake")
            await wait_until(lambda: manager.status("fake") == "starting", timeout=2)
        assert manager.status("fake") == "running"
        assert len(lines(marker)) == 1


async def test_idle_server_is_stopped_and_restarts_on_demand(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": server_table(idle_timeout=0.4)})
    async with open_manager(config) as manager:
        await manager.call_tool("fake", "echo", {"text": "x"})
        assert manager.status("fake") == "running"
        await wait_until(lambda: manager.status("fake") == "stopped")
        assert manager.last_error("fake") is None
        assert text_of(await manager.call_tool("fake", "echo", {"text": "again"})) == "again"
        assert len(lines(marker)) == 2


async def test_in_flight_call_is_not_reaped(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any
) -> None:
    config = make_config(tmp_path, {"fake": server_table(idle_timeout=0.2)})
    async with open_manager(config) as manager:
        result = await manager.call_tool("fake", "slow", {"seconds": 1.0})
        assert text_of(result) == "done"


async def test_keep_alive_server_is_never_idle_stopped(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any
) -> None:
    config = make_config(tmp_path, {"fake": server_table(idle_timeout=0.2, keep_alive=True)})
    async with open_manager(config) as manager:
        await manager.ensure_started("fake")
        await anyio.sleep(1.0)
        assert manager.status("fake") == "running"


async def test_max_running_evicts_least_recently_used(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any
) -> None:
    servers = {name: server_table(name) for name in ("a", "b", "c")}
    config = make_config(tmp_path, servers, {"max_running": 2})
    async with open_manager(config) as manager:
        await manager.call_tool("a", "echo", {"text": "1"})
        await manager.call_tool("b", "echo", {"text": "2"})
        await manager.call_tool("a", "echo", {"text": "3"})  # b is now least recently used
        await manager.call_tool("c", "echo", {"text": "4"})
        assert sorted(manager.running()) == ["a", "c"]
        assert manager.status("b") == "stopped"


async def test_crash_reports_error_then_restarts(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": server_table()})
    async with open_manager(config) as manager:
        await manager.ensure_started("fake")
        with pytest.raises(UpstreamError, match="crash") as info:
            await manager.call_tool("fake", "crash", {})
        assert "crashing on request" in str(info.value)
        await wait_until(lambda: "exited unexpectedly" in (manager.last_error("fake") or ""))
        assert manager.status("fake") == "stopped"  # not "failed": the next call restarts it

        assert text_of(await manager.call_tool("fake", "echo", {"text": "back"})) == "back"
        assert manager.status("fake") == "running" and manager.last_error("fake") is None
        assert len(lines(marker)) == 2


async def test_server_error_code_is_not_mistaken_for_a_crash(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"db": server_table("db", fake_opts={"tools": ["echo", "fail"]})})
    async with open_manager(config) as manager:
        with pytest.raises(UpstreamError) as info:
            await manager.call_tool("db", "fail", {"message": "permission denied for table users"})
        assert "rejected the call to 'fail': permission denied for table users" in str(info.value)
        assert "crash" not in str(info.value)
        assert manager.status("db") == "running" and manager.last_error("db") is None
        assert len(lines(marker)) == 1


async def test_structured_content_is_passed_through_unvalidated(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any
) -> None:
    config = make_config(tmp_path, {"fake": server_table(fake_opts={"tools": ["sloppy"]})})
    async with open_manager(config) as manager:
        result = await manager.call_tool("fake", "sloppy", {})
        assert not result.is_error and text_of(result) == "useful text"
        assert result.structured_content == {"n": "oops"}


async def test_malformed_reply_fails_the_waiting_call_fast(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any
) -> None:
    """The SDK drops an unparseable reply; the one waiting call must not sit out call_timeout."""
    config = make_config(tmp_path, {"fake": server_table(fake_opts={"tools": ["garble", "echo"]}, call_timeout=60)})
    async with open_manager(config) as manager:
        with anyio.fail_after(15):
            with pytest.raises(UpstreamError) as info:
                await manager.call_tool("fake", "garble", {})
        assert info.value.kind == "malformed_response" and "malformed reply" in str(info.value)
        assert text_of(await manager.call_tool("fake", "echo", {"text": "ok"})) == "ok"  # server keeps serving


async def test_unwritable_catalog_never_breaks_the_lifecycle(
    tmp_path: Path,
    make_config: MakeConfig,
    server_table: Any,
    catalog: Catalog,
    open_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def denied() -> None:
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(catalog, "save", denied)
    config = make_config(
        tmp_path, {"fake": server_table(), "broken": server_table("broken", fake_opts={"fail_start": True})}
    )
    with anyio.fail_after(30):
        async with open_manager(config) as manager:
            assert text_of(await manager.call_tool("fake", "echo", {"text": "hi"})) == "hi"
            assert manager.status("fake") == "running"
            assert "echo" in [t.name for t in await manager.list_tools("fake")]  # kept in memory
            with pytest.raises(UpstreamError, match="failed to start"):
                await manager.ensure_started("broken")
            assert manager.status("broken") == "failed"
            assert text_of(await manager.call_tool("fake", "echo", {"text": "still"})) == "still"


async def test_call_survives_eviction_while_waiting(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any
) -> None:
    """A call parked on a server that max_running evicts meanwhile restarts it instead of failing."""
    config = make_config(
        tmp_path, {"github": server_table("github"), "linear": server_table("linear")}, {"max_running": 1}
    )
    results: dict[str, str] = {}

    async def call(server: str) -> None:
        results[server] = text_of(await manager.call_tool(server, "echo", {"text": server}))

    async with open_manager(config) as manager:
        await manager.call_tool("github", "echo", {"text": "warm"})
        async with anyio.create_task_group() as tg:
            tg.start_soon(call, "linear")
            tg.start_soon(call, "github")
    assert results == {"linear": "linear", "github": "github"}


async def test_http_upstream_reports_missing_authentication(
    tmp_path: Path, make_config: MakeConfig, open_manager: Any
) -> None:
    class Unauthorized(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            # Drain the request body first: closing with unread data makes Windows send a TCP RST,
            # which asyncio's proactor surfaces as a stray ConnectionResetError at teardown.
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(401)
            self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_DELETE = do_POST

        def log_message(self, *args: Any) -> None:
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Unauthorized)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        origin = f"http://127.0.0.1:{httpd.server_address[1]}"
        config = make_config(tmp_path, {"remote": {"url": f"{origin}/mcp/sk-path-key?api_key=sk-query-key"}})
        async with open_manager(config) as manager:
            with pytest.raises(UpstreamError) as info:
                await manager.ensure_started("remote")
    finally:
        httpd.shutdown()
        httpd.server_close()
    message = str(info.value)
    assert "failed to start" in message and f"HTTP 401 from {origin}:" in message
    assert "sk-path-key" not in message and "sk-query-key" not in message  # keys in URLs stay out of errors
    assert "requires authentication" in message and "OAuth" in message


async def test_remote_transports_outlast_the_call_timeout(
    tmp_path: Path, make_config: MakeConfig, open_manager: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read timeouts exceed call_timeout, and streamable HTTP results are not capped at 1 MiB."""
    seen: dict[str, Any] = {}

    @asynccontextmanager
    async def fake_http(url: str, *, http_client: Any, max_sse_event_size: int | None) -> AsyncIterator[Any]:
        seen["http"] = (http_client.timeout.read, max_sse_event_size)
        raise OSError("not connecting in this test")
        yield

    @asynccontextmanager
    async def fake_sse(url: str, **kwargs: Any) -> AsyncIterator[Any]:
        seen["sse"] = kwargs["sse_read_timeout"]
        raise OSError("not connecting in this test")
        yield

    monkeypatch.setattr(upstream, "streamable_http_client", fake_http)
    monkeypatch.setattr(upstream, "sse_client", fake_sse)
    config = make_config(
        tmp_path,
        {
            "builds": {"url": "http://127.0.0.1:9/mcp", "call_timeout": 1800},
            "events": {"url": "http://127.0.0.1:9/sse", "transport": "sse"},
        },
    )
    async with open_manager(config) as manager:
        for server in ("builds", "events"):
            with pytest.raises(UpstreamError):
                await manager.ensure_started(server)
    assert seen["http"] == (1830, None)
    assert seen["sse"] == 630  # default idle_timeout 600 + 30: an idle stream is reaped, not dropped


async def test_deny_tools_enforced_without_spawning(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": server_table(deny_tools=["cr*", "slow"])})
    async with open_manager(config) as manager:
        with pytest.raises(UpstreamError, match="blocked"):
            await manager.call_tool("fake", "crash", {})
        assert lines(marker) == []
        tools = await manager.list_tools("fake")
        assert sorted(t.name for t in tools) == ["add", "bump_tools", "echo"]


async def test_tools_list_changed_refreshes_catalog_and_notifies(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, catalog: Catalog, open_manager: Any
) -> None:
    changed: list[str] = []

    async def on_tools_changed(server: str) -> None:
        changed.append(server)

    config = make_config(tmp_path, {"fake": server_table()})
    async with open_manager(config, on_tools_changed=on_tools_changed) as manager:
        await manager.call_tool("fake", "bump_tools", {})
        await wait_until(lambda: changed == ["fake"])
        assert catalog.find_tool("fake", "bumped") is not None
        assert "bumped" in [t.name for t in await manager.list_tools("fake")]


async def test_startup_failure_reaches_all_waiters_with_stderr_tail(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, catalog: Catalog, open_manager: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": server_table(fake_opts={"fail_start": True, "startup_delay": 0.3})})
    errors: list[str] = []

    async def start() -> None:
        try:
            await manager.ensure_started("fake")
        except UpstreamError as exc:
            errors.append(str(exc))

    async with open_manager(config) as manager:
        async with anyio.create_task_group() as tg:
            for _ in range(3):
                tg.start_soon(start)
        assert len(errors) == 3 and len(set(errors)) == 1
        assert "failed to start" in errors[0]
        assert "simulated startup failure" in errors[0]
        assert len(lines(marker)) == 1
        assert manager.status("fake") == "failed"

        # Waiters are released before a worker thread persists the error to the catalog.
        def error_recorded() -> bool:
            cached = catalog.get("fake")
            return cached is not None and "simulated startup failure" in (cached.error or "")

        await wait_until(error_recorded)


async def test_startup_timeout(tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any) -> None:
    config = make_config(tmp_path, {"fake": server_table(startup_timeout=0.5, fake_opts={"startup_delay": 5})})
    async with open_manager(config) as manager:
        started = time.monotonic()
        with pytest.raises(UpstreamError, match="timed out after 0.5s"):
            await manager.ensure_started("fake")
        assert time.monotonic() - started < 4
        assert manager.status("fake") == "failed"


async def test_call_timeout_keeps_upstream_running(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": server_table(call_timeout=1.0)})
    async with open_manager(config) as manager:
        with pytest.raises(UpstreamError, match="timed out after 1s"):
            await manager.call_tool("fake", "slow", {"seconds": 5})
        assert manager.status("fake") == "running"
        assert text_of(await manager.call_tool("fake", "echo", {"text": "ok"})) == "ok"
        assert len(lines(marker)) == 1


async def test_stop_kills_grandchildren(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any
) -> None:
    heartbeat = tmp_path / "heartbeat.txt"
    config = make_config(tmp_path, {"fake": server_table(fake_opts={"grandchild_file": heartbeat})})
    async with open_manager(config) as manager:
        await manager.ensure_started("fake")
        await wait_until(lambda: len(lines(heartbeat)) > 2)
        await manager.stop("fake")
        assert manager.status("fake") == "stopped"
    grandchild = int(lines(heartbeat)[-1])
    await wait_until(lambda: not process_alive(grandchild))


async def test_unknown_and_disabled_servers(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any
) -> None:
    config = make_config(tmp_path, {"fake": server_table(), "off": server_table("off", enabled=False)})
    async with open_manager(config) as manager:
        with pytest.raises(UpstreamError, match="not a configured server.*Available servers: fake"):
            await manager.ensure_started("nope")
        with pytest.raises(UpstreamError, match="disabled"):
            await manager.call_tool("off", "echo", {"text": "x"})


async def test_missing_env_var_is_a_connect_error(
    tmp_path: Path, make_config: MakeConfig, server_table: Any, open_manager: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SWITCHBOARD_TEST_TOKEN", raising=False)
    config = make_config(tmp_path, {"fake": server_table(env={"TOKEN": "${SWITCHBOARD_TEST_TOKEN}"})})
    async with open_manager(config) as manager:
        with pytest.raises(UpstreamError, match="SWITCHBOARD_TEST_TOKEN"):
            await manager.ensure_started("fake")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows .cmd shim resolution")
async def test_windows_cmd_shim_on_path_and_tree_kill(
    tmp_path: Path,
    make_config: MakeConfig,
    fake_server_cmd: FakeServerCmd,
    open_manager: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare name resolving to a ``.cmd`` shim (like ``npx``) starts, and stop kills cmd.exe's children."""
    heartbeat = tmp_path / "heartbeat.txt"
    python, args = fake_server_cmd("shim", grandchild_file=heartbeat)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "fakeshim.cmd").write_text(f'@"{python}" {subprocess.list2cmdline(args)} %*\r\n', encoding="utf-8")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    config = make_config(tmp_path, {"shim": {"command": "fakeshim", "args": ["--tools", "echo"]}})
    async with open_manager(config) as manager:
        assert text_of(await manager.call_tool("shim", "echo", {"text": "via cmd"})) == "via cmd"
        await wait_until(lambda: len(lines(heartbeat)) > 2)
    grandchild = int(lines(heartbeat)[-1])
    await wait_until(lambda: not process_alive(grandchild))
