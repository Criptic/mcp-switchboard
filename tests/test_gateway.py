"""Behavioural tests for the gateway: in-process over the SDK's memory transport, plus one real stdio run."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import mcp_types as types
import pytest
import tomlkit
from mcp import Client
from mcp.client.session import IncomingMessage
from mcp.client.stdio import StdioServerParameters
from mcp.shared.subscriptions import ToolsListChanged
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from mcp_switchboard import __version__
from mcp_switchboard.buildinfo import build_id
from mcp_switchboard.catalog import Catalog, ToolEntry
from mcp_switchboard.config import Config, parse_config
from mcp_switchboard.gateway import Gateway, build_instructions, build_server
from mcp_switchboard.upstream import UpstreamManager

from .conftest import FakeServerCmd, MakeConfig, process_alive

pytestmark = pytest.mark.anyio

META_TOOLS = {
    "list_servers",
    "search_tools",
    "describe_tools",
    "call_tool",
    "get_result",
    "list_resources",
    "read_resource",
    "get_prompt",
}


def lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def text_of(result: types.CallToolResult) -> str:
    block = result.content[0]
    assert isinstance(block, types.TextContent)
    return block.text


def json_of(result: types.CallToolResult) -> Any:
    assert not result.is_error, text_of(result)
    return json.loads(text_of(result))


async def wait_until(predicate: Callable[[], bool], timeout: float = 15.0) -> None:
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.05)


@pytest.fixture
def marker(tmp_path: Path) -> Path:
    return tmp_path / "marker.txt"


@pytest.fixture
def fake_table(fake_server_cmd: FakeServerCmd, marker: Path) -> Callable[..., dict[str, Any]]:
    """``[servers.<name>]`` table for the fake server (spawns append to ``marker``)."""

    def build(name: str = "fake", **table: Any) -> dict[str, Any]:
        command, args = fake_server_cmd(name, marker_file=marker)
        return {"description": "Fake test server: echo text, add numbers", "command": command, "args": args, **table}

    return build


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    return Catalog(tmp_path / "cache" / "catalog.json")


@dataclass
class Session:
    client: Client
    manager: UpstreamManager
    notifications: list[IncomingMessage] = field(default_factory=list)

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> types.CallToolResult:
        return await self.client.call_tool(name, arguments)

    async def tool_names(self) -> set[str]:
        return {t.name for t in (await self.client.list_tools(cache_mode="refresh")).tools}


@pytest.fixture
def connect(tmp_path: Path, catalog: Catalog) -> Callable[[Config], Any]:
    """Open an UpstreamManager plus the gateway, connected to an in-process SDK client."""

    @asynccontextmanager
    async def opener(config: Config, mode: str = "legacy") -> AsyncIterator[Session]:
        gateway: Gateway | None = None

        async def on_tools_changed(server: str) -> None:
            assert gateway is not None
            await gateway.upstream_tools_changed(server)

        async with UpstreamManager(
            config, catalog, log_dir=tmp_path / "logs", on_tools_changed=on_tools_changed
        ) as manager:
            gateway = Gateway(config, manager, catalog)
            session: Session | None = None

            async def on_message(message: IncomingMessage) -> None:
                assert session is not None
                session.notifications.append(message)

            async with Client(gateway.server, mode=mode, message_handler=on_message) as client:
                session = Session(client, manager)
                yield session

    return opener


def cache_fake_tools(catalog: Catalog, config: Config, name: str = "fake") -> None:
    """Pretend ``name`` was indexed earlier, so searching it needs no spawn."""
    tools = [
        ToolEntry(name, "echo", "Echo the given text back.", {"type": "object", "properties": {"text": {}}}),
        ToolEntry(name, "add", "Add two numbers and return the sum.", {"type": "object"}),
    ]
    catalog.update(name, config.servers[name].fingerprint(), tools)


# --------------------------------------------------------------------------- discovery mode


async def test_discovery_mode_exposes_only_meta_tools_and_spawns_nothing(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": fake_table(tags=["testing"])})
    async with connect(config) as s:
        listed = (await s.client.list_tools()).tools
        assert {t.name for t in listed} == META_TOOLS
        by_name = {t.name: t for t in listed}
        for name in ("list_servers", "search_tools", "describe_tools"):
            assert by_name[name].annotations is not None and by_name[name].annotations.read_only_hint
        assert by_name["call_tool"].annotations is None
        # The directory is in the tool description too, for clients that drop the instructions.
        directory = "Servers: fake (Fake test server: echo text, add numbers)."
        assert directory in (by_name["search_tools"].description or "")
        assert "- fake: Fake test server: echo text, add numbers [testing] (not indexed yet)" in (
            s.client.instructions or ""
        )
        tools_cap = s.client.server_capabilities.tools
        assert tools_cap is not None and not tools_cap.list_changed
    assert lines(marker) == []


async def test_list_servers_and_search_on_cached_catalog_do_not_spawn(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any, catalog: Catalog, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": fake_table(), "other": fake_table("other", enabled=False)})
    cache_fake_tools(catalog, config)
    async with connect(config) as s:
        servers = json_of(await s.call("list_servers"))["servers"]
        assert servers == [
            {
                "name": "fake",
                "description": "Fake test server: echo text, add numbers",
                "status": "stopped",
                "tool_count": 2,
            }
        ]
        hits = json_of(await s.call("search_tools", {"query": "echo text"}))["hits"]
        assert "name:echo" in hits[0].pop("why")
        assert hits[0] == {"server": "fake", "tool": "echo", "summary": "Echo the given text back."}
        assert json_of(await s.call("search_tools", {"query": "zebra giraffe"}))["hits"] == []
        assert "(2 tools)" in (s.client.instructions or "")
        assert s.manager.running() == []
    assert lines(marker) == []


async def test_describe_tools_indexes_an_unindexed_server(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": fake_table()})
    async with connect(config) as s:
        hits = json_of(await s.call("search_tools", {"query": "add numbers"}))["hits"]
        assert hits[0].pop("why")
        assert hits == [
            {
                "server": "fake",
                "summary": "Fake test server: echo text, add numbers",
                "note": 'Tools not indexed yet: call describe_tools(server="fake") to list them.',
            }
        ]
        assert lines(marker) == []

        listing = json_of(await s.call("describe_tools", {"server": "fake"}))
        assert len(lines(marker)) == 1
        assert {t["name"] for t in listing["tools"]} == {"echo", "add", "slow", "crash", "bump_tools"}
        assert {"name": "add", "summary": "Add two numbers and return the sum."} in listing["tools"]

        detail = json_of(await s.call("describe_tools", {"server": "fake", "tools": ["add"]}))["tools"][0]
        assert detail["inputSchema"]["required"] == ["a", "b"]
        assert "outputSchema" not in detail and detail["has_output_schema"] is True  # v0.4: only on request
        args = {"server": "fake", "tools": ["add"], "with_output_schema": True}
        detail = json_of(await s.call("describe_tools", args))["tools"][0]
        assert detail["outputSchema"]["properties"] == {"result": {"type": "number"}}

        bad = await s.call("describe_tools", {"server": "fake", "tools": ["ecko"]})
        assert bad.is_error and "Did you mean echo?" in text_of(bad)
        assert len(lines(marker)) == 1  # the indexed catalog answered


async def test_call_tool_spawns_lazily_and_passes_results_through(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": fake_table()})
    async with connect(config) as s:
        assert lines(marker) == []
        result = await s.call("call_tool", {"server": "fake", "tool": "add", "arguments": {"a": 2, "b": 3}})
        assert not result.is_error
        assert text_of(result) == "5"
        assert result.structured_content == {"result": 5}
        assert len(lines(marker)) == 1

        echoed = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": '{"text": "hi"}'})
        assert text_of(echoed) == "hi"
        assert len(lines(marker)) == 1  # reused the running upstream

        status = json_of(await s.call("list_servers"))["servers"][0]
        assert status["status"] == "running" and status["tool_count"] == 5


async def test_unknown_names_get_suggestions(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any, catalog: Catalog, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": fake_table(), "off": fake_table("off", enabled=False)})
    cache_fake_tools(catalog, config)
    async with connect(config) as s:
        bad_meta = await s.call("search_tool", {"query": "x"})
        assert bad_meta.is_error and "Did you mean search_tools" in text_of(bad_meta)

        bad_server = await s.call("call_tool", {"server": "fak", "tool": "echo"})
        assert bad_server.is_error and "Did you mean fake?" in text_of(bad_server)

        disabled = await s.call("describe_tools", {"server": "off"})
        assert disabled.is_error and "disabled" in text_of(disabled)

        missing_arg = await s.call("call_tool", {"server": "fake"})
        assert missing_arg.is_error and "'tool'" in text_of(missing_arg)

        bad_tool = await s.call("call_tool", {"server": "fake", "tool": "ech", "arguments": {"text": "x"}})
        assert bad_tool.is_error
        assert "Unknown tool 'ech'" in text_of(bad_tool) and "Did you mean echo" in text_of(bad_tool)
        # The fresh cache lacked 'ech', so the gateway re-listed the real server before giving up.
        assert len(lines(marker)) == 1


async def test_crashing_upstream_is_an_error_result_and_the_gateway_keeps_serving(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": fake_table()})
    async with connect(config) as s:
        crashed = await s.call("call_tool", {"server": "fake", "tool": "crash"})
        assert crashed.is_error
        assert "fake" in text_of(crashed)

        await wait_until(lambda: s.manager.last_error("fake") is not None)  # teardown finishes asynchronously
        servers = json_of(await s.call("list_servers"))["servers"]
        assert servers[0]["status"] == "stopped" and "exited unexpectedly" in servers[0]["last_error"]

        again = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "back"}})
        assert text_of(again) == "back"
        assert len(lines(marker)) == 2
        servers = json_of(await s.call("list_servers"))["servers"]
        assert servers[0]["status"] == "running" and "last_error" not in servers[0]


async def test_flat_tool_arguments_are_accepted(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": fake_table()})
    async with connect(config) as s:
        flat = await s.call("call_tool", {"server": "fake", "tool": "echo", "text": "flat"})
        assert not flat.is_error and text_of(flat) == "flat"
        for blank in (None, "", "  "):  # a null or blank `arguments` is absent (matches args_digest)
            beside = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": blank, "text": "b"})
            assert not beside.is_error and text_of(beside) == "b"
        mixed =await s.call("call_tool", {"server": "fake", "tool": "echo", "text": "x", "arguments": {"text": "y"}})
        assert mixed.is_error and "Unexpected top-level keys ['text']" in text_of(mixed)


async def test_failing_start_is_an_error_result(
    tmp_path: Path, make_config: MakeConfig, fake_server_cmd: FakeServerCmd, connect: Any
) -> None:
    command, args = fake_server_cmd("broken", fail_start=True)
    config = make_config(tmp_path, {"broken": {"command": command, "args": args}})
    async with connect(config) as s:
        result = await s.call("describe_tools", {"server": "broken"})
        assert result.is_error
        assert "failed to start" in text_of(result) and "missing credentials" in text_of(result)
        assert json_of(await s.call("list_servers"))["servers"][0]["status"] == "failed"


async def test_idle_upstream_is_stopped(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": fake_table(idle_timeout=0.3)})
    async with connect(config) as s:
        await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "x"}})
        assert s.manager.running() == ["fake"]
        await wait_until(lambda: s.manager.status("fake") == "stopped")
        assert json_of(await s.call("list_servers"))["servers"][0]["status"] == "stopped"
        pid = int(lines(marker)[0].split()[1])
        await wait_until(lambda: not process_alive(pid))  # the process is gone, not just marked stopped


# --------------------------------------------------------------------------- activate mode


def tool_list_changes(s: Session) -> int:
    return sum(isinstance(m, types.ToolListChangedNotification) for m in s.notifications)


async def test_activate_mode_lists_native_tools_and_announces_changes(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": fake_table(deny_tools=["crash"])}, {"expose": "activate"})
    async with connect(config) as s:
        tools_cap = s.client.server_capabilities.tools
        assert tools_cap is not None and tools_cap.list_changed
        assert await s.tool_names() == META_TOOLS | {"activate_server", "deactivate_server"}
        assert "activate_server(server)" in (s.client.instructions or "")
        assert lines(marker) == []

        activated = json_of(await s.call("activate_server", {"server": "fake"}))
        assert "fake__echo" in activated["tools"] and "fake__crash" not in activated["tools"]
        await wait_until(lambda: tool_list_changes(s) == 1)
        listed = {t.name: t for t in (await s.client.list_tools(cache_mode="refresh")).tools}
        assert {"fake__echo", "fake__add", "fake__bump_tools"} <= set(listed)
        assert "fake__crash" not in listed
        assert (listed["fake__echo"].description or "").startswith("[fake] Echo the given text")
        assert listed["fake__add"].input_schema["required"] == ["a", "b"]

        added = await s.call("fake__add", {"a": 1, "b": 2})
        assert added.structured_content == {"result": 3}

        json_of(await s.call("activate_server", {"server": "fake"}))  # idempotent: no new notification
        json_of(await s.call("deactivate_server", {"server": "fake"}))
        await wait_until(lambda: tool_list_changes(s) == 2)
        assert await s.tool_names() == META_TOOLS | {"activate_server", "deactivate_server"}


async def test_activate_mode_forwards_upstream_tool_list_changes(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": fake_table()}, {"expose": "activate"})
    async with connect(config) as s:
        await s.call("activate_server", {"server": "fake"})
        await wait_until(lambda: tool_list_changes(s) == 1)
        assert text_of(await s.call("fake__bump_tools")) == "bumped"
        await wait_until(lambda: tool_list_changes(s) == 2)
        assert "fake__bumped" in await s.tool_names()


async def test_activate_mode_on_the_2026_protocol_announces_changes_via_listen(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": fake_table()}, {"expose": "activate"})
    async with connect(config, mode="auto") as s:
        assert s.client.protocol_version in MODERN_PROTOCOL_VERSIONS
        async with s.client.listen(tools_list_changed=True) as subscription:
            json_of(await s.call("activate_server", {"server": "fake"}))
            with anyio.fail_after(10):
                event = await anext(aiter(subscription))
            assert isinstance(event, ToolsListChanged)
        assert "fake__echo" in await s.tool_names()
        assert text_of(await s.call("fake__echo", {"text": "modern"})) == "modern"


async def test_native_names_route_for_any_valid_server_name(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, connect: Any
) -> None:
    """Server names may contain '__' or end in '_'; their native tools must still route."""
    config = make_config(tmp_path, {"git_": fake_table("git_"), "my__db": fake_table("my__db")}, {"expose": "activate"})
    async with connect(config) as s:
        for server in ("git_", "my__db"):
            json_of(await s.call("activate_server", {"server": server}))
        names = await s.tool_names()
        assert {"git___echo", "my__db__echo"} <= names
        assert text_of(await s.call("git___echo", {"text": "a"})) == "a"
        assert text_of(await s.call("my__db__echo", {"text": "b"})) == "b"


async def test_colliding_native_names_are_listed_once(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, catalog: Catalog, connect: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"a": fake_table("a"), "a__b": fake_table("a__b")}, {"expose": "activate"})
    schema = {"type": "object"}
    catalog.update("a", config.servers["a"].fingerprint(), [ToolEntry("a", "b__c", "From a.", schema)])
    catalog.update("a__b", config.servers["a__b"].fingerprint(), [ToolEntry("a__b", "c", "From a__b.", schema)])
    async with connect(config) as s:
        for server in ("a", "a__b"):
            json_of(await s.call("activate_server", {"server": server}))
        listed = [t.name for t in (await s.client.list_tools(cache_mode="refresh")).tools]
        assert listed.count("a__b__c") == 1
    assert lines(marker) == []


# --------------------------------------------------------------------------- instructions & build_server


def test_instructions_stay_compact_with_many_servers(tmp_path: Path) -> None:
    servers = {f"server{i:02d}": {"command": "x", "description": "word " * 80, "tags": ["a", "b"]} for i in range(60)}
    config = parse_config({"servers": servers})
    text = build_instructions(config, Catalog(tmp_path / "catalog.json"))
    assert len(text) <= 2500
    assert "- server00" in text and "call_tool(server, tool, arguments)" in text
    assert "more (call list_servers)" in text


def test_instructions_without_servers(tmp_path: Path) -> None:
    text = build_instructions(parse_config({}), Catalog(tmp_path / "catalog.json"))
    assert "no upstream MCP servers are configured" in text


async def test_build_server_returns_a_named_lowlevel_server(
    tmp_path: Path, make_config: MakeConfig, fake_table: Any, catalog: Catalog
) -> None:
    config = make_config(tmp_path, {"fake": fake_table()})
    async with UpstreamManager(config, catalog, log_dir=tmp_path / "logs") as manager:
        server = build_server(config, manager, catalog)
        assert server.name == "switchboard"
        async with Client(server, mode="legacy") as client:
            assert {t.name for t in (await client.list_tools()).tools} == META_TOOLS


# --------------------------------------------------------------------------- end to end over real stdio


async def test_end_to_end_over_stdio(
    tmp_path: Path, tmp_home: Path, make_config: MakeConfig, fake_table: Any, marker: Path
) -> None:
    config = make_config(tmp_path, {"fake": fake_table()})
    assert config.path is not None
    old_events = tmp_home / "logs" / "events" / "2000-01-01"
    old_events.mkdir(parents=True)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_switchboard", "serve", "--config", str(config.path)],
        env=dict(os.environ),
        cwd=str(tmp_path),
    )
    with anyio.fail_after(100):
        async with Client(params, mode="legacy") as client:
            assert client.server_info is not None and client.server_info.name == "switchboard"
            assert {t.name for t in (await client.list_tools()).tools} == META_TOOLS
            assert lines(marker) == []  # serve startup and tools/list spawn nothing
            result = await client.call_tool(
                "call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "hi"}}
            )
            assert not result.is_error and text_of(result) == "hi"
            assert len(lines(marker)) == 1

            # v0.4: a server added to the config file while the gateway runs is usable right away
            stamp = config.path.stat().st_mtime_ns + 1_000_000_000
            config.path.write_text(
                tomlkit.dumps({"servers": {"fake": fake_table(), "late": fake_table("late")}}), encoding="utf-8"
            )
            os.utime(config.path, ns=(stamp, stamp))
            late = await client.call_tool("call_tool", {"server": "late", "tool": "echo", "arguments": {"text": "yo"}})
            assert not late.is_error and text_of(late) == "yo"

    upstream_pid = int(lines(marker)[0].split()[1])
    await wait_until(lambda: not process_alive(upstream_pid))  # no orphaned upstream after disconnect
    log = (tmp_home / "logs" / "gateway.log").read_text(encoding="utf-8")
    assert "gateway stopped" in log  # stdin EOF led to a clean shutdown, not a kill
    assert "Traceback" not in log

    assert not old_events.exists()  # retention cleanup on start
    (events_file,) = (tmp_home / "logs" / "events").glob("*/*.jsonl")
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines()]
    kinds = [e["event"] for e in events]
    assert kinds[0] == "gateway_start" and kinds[-1] == "gateway_stop"
    assert {"upstream_start", "call", "upstream_stop", "config_reload"} <= set(kinds)
    assert events[0]["version"] == __version__ and events[0]["build"] == build_id()
    assert events[-1]["reason"] == "eof"
    assert events[0]["client"] is None and events[0]["servers"] == ["fake"] and events[0]["expose"] == "discovery"
    assert events[0]["schema_tokens"]["lazy"] > 0 and events[0]["schema_tokens"]["eager"] == 0  # nothing cached
    call = next(e for e in events if e["event"] == "call")
    assert call["client"] == {"name": "mcp", "version": "0.1.0"} and call["cold_start"] is True
    assert events[-1]["calls"] == 2 and len({e["gw"] for e in events}) == 1
