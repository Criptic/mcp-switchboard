"""v0.2 gateway behaviour: event log, result _meta, usage notes, dynamic tool sets and progress."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import mcp_types as types
import pytest
from mcp import Client

from mcp_switchboard.catalog import Catalog
from mcp_switchboard.config import Config
from mcp_switchboard.events import RESULT_META_KEY, EventLog, args_digest
from mcp_switchboard.gateway import NOTES_SHOWN, Gateway, build_instructions
from mcp_switchboard.upstream import UpstreamManager

from .conftest import FakeServerCmd, MakeConfig

pytestmark = pytest.mark.anyio

NOTES = "Ask the user before calling paid tools."


def text_of(result: types.CallToolResult, index: int = 0) -> str:
    block = result.content[index]
    assert isinstance(block, types.TextContent)
    return block.text


def texts(result: types.CallToolResult) -> list[str]:
    return [b.text for b in result.content if isinstance(b, types.TextContent)]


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
def table(fake_server_cmd: FakeServerCmd, marker: Path) -> Callable[..., dict[str, Any]]:
    """``[servers.<name>]`` for the fake server; ``fake`` holds fake_server flags."""

    def build(name: str = "fake", *, fake: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        command, args = fake_server_cmd(name, marker_file=marker, **(fake or {}))
        return {"description": "Fake test server: echo text, add numbers", "command": command, "args": args, **extra}

    return build


@dataclass
class Session:
    client: Client
    manager: UpstreamManager
    gateway: Gateway
    events: EventLog

    async def call(self, name: str, arguments: dict[str, Any] | None = None, **kwargs: Any) -> types.CallToolResult:
        return await self.client.call_tool(name, arguments, **kwargs)

    def logged(self, event: str | None = None) -> list[dict[str, Any]]:
        path = self.events.path
        if path is None or not path.exists():
            return []
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return [e for e in lines if event is None or e["event"] == event]


@pytest.fixture
def connect(tmp_path: Path) -> Callable[..., Any]:
    """Gateway + manager sharing one EventLog under ``tmp_path/events``, with an in-process client."""

    @asynccontextmanager
    async def opener(config: Config, mode: str = "legacy") -> AsyncIterator[Session]:
        catalog = Catalog(tmp_path / "cache" / "catalog.json")
        events = EventLog(tmp_path / "events", profile=None)
        gateway: Gateway | None = None

        async def on_tools_changed(server: str) -> None:
            assert gateway is not None
            await gateway.upstream_tools_changed(server)

        async with UpstreamManager(
            config, catalog, log_dir=tmp_path / "logs", on_tools_changed=on_tools_changed, events=events
        ) as manager:
            gateway = Gateway(config, manager, catalog, events=events)
            async with Client(gateway.server, mode=mode) as client:
                yield Session(client, manager, gateway, events)

    return opener


# --------------------------------------------------------------------------- A: event log + _meta


async def test_calls_are_logged_with_cold_start_and_result_meta(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table()})
    async with connect(config) as s:
        first = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "hi"}})
        second = await s.call("call_tool", {"server": "fake", "tool": "echo", "text": "flat"})
        assert texts(first) == ["hi"] and texts(second) == ["flat"]

        starts = s.logged("upstream_start")
        assert len(starts) == 1
        assert starts[0]["server"] == "fake" and starts[0]["reason"] == "call" and starts[0]["transport"] == "stdio"
        assert starts[0]["tool_count"] == 5 and starts[0]["startup_ms"] >= 0

        cold, warm = s.logged("call")
        assert cold["cold_start"] is True and cold["startup_ms"] == starts[0]["startup_ms"]
        assert cold["duration_ms"] >= cold["startup_ms"]
        assert warm["cold_start"] is False and warm["startup_ms"] is None
        assert cold["args_digest"] == args_digest({"text": "hi"}) and warm["args_digest"] == args_digest({"text": "flat"})
        assert cold["mode"] == "call_tool" and cold["is_error"] is False and cold["content_types"] == ["text"]
        assert cold["client"] == {"name": "mcp", "version": "0.1.0"}  # the SDK client's initialize clientInfo

        for result, event in ((first, cold), (second, warm)):
            assert result.meta is not None
            assert result.meta[RESULT_META_KEY] == {
                "call_id": event["call_id"],
                "server": "fake",
                "tool": "echo",
                "duration_ms": event["duration_ms"],
                "cold_start": event["cold_start"],
            }
    stops = s.logged("upstream_stop")
    assert [(e["server"], e["reason"], e["calls"]) for e in stops] == [("fake", "shutdown", 2)]
    assert stops[0]["uptime_s"] >= 0


async def test_meta_tools_are_logged(tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any) -> None:
    config = make_config(tmp_path, {"fake": table()})
    async with connect(config) as s:
        await s.call("list_servers")
        await s.call("search_tools", {"query": "echo " * 60})
        await s.call("describe_tools", {"server": "fake"})
        await s.call("describe_tools", {"server": "nope"})
        listed, searched, described, failed = s.logged("meta")
    assert (listed["tool"], listed["server"], listed["result_count"], listed["is_error"]) == (
        "list_servers",
        None,
        1,
        False,
    )
    assert searched["tool"] == "search_tools" and len(searched["query"]) == 200 and searched["result_count"] == 1
    assert described["server"] == "fake" and described["result_count"] == 5 and described["duration_ms"] >= 0
    assert failed["is_error"] is True and failed["server"] == "nope"
    assert [e["reason"] for e in s.logged("upstream_start")] == ["describe"]


async def test_gateway_errors_are_prefixed_and_classified(
    tmp_path: Path, make_config: MakeConfig, table: Any, fake_server_cmd: FakeServerCmd, connect: Any
) -> None:
    command, args = fake_server_cmd("broken", fail_start=True)
    servers = {
        "fake": table(deny_tools=["add"], call_timeout=0.5),
        "broken": {"command": command, "args": args},
    }
    config = make_config(tmp_path, servers)
    async with connect(config) as s:
        cases = {
            "unknown_tool": {"server": "fake", "tool": "ech"},
            "denied": {"server": "fake", "tool": "add", "arguments": {"a": 1, "b": 2}},
            "bad_arguments": {"server": "fake"},
            "start_failed": {"server": "broken", "tool": "echo"},
            "timeout": {"server": "fake", "tool": "slow", "arguments": {"seconds": 3}},
            "crash": {"server": "fake", "tool": "crash"},
        }
        for kind, request in cases.items():
            result = await s.call("call_tool", request)
            assert result.is_error, kind
            assert text_of(result).startswith("switchboard: "), text_of(result)
            assert result.meta is not None and RESULT_META_KEY in result.meta
            event = s.logged("call")[-1]
            assert event["error_kind"] == kind and event["is_error"] is True and event["error"], event
        assert s.logged("call")[2]["tool"] is None  # missing argument: logged without a tool
        failed = s.logged("upstream_start_failed")
        assert failed[0]["server"] == "broken" and "missing credentials" in failed[0]["error"]
        assert len(failed[0]["error"]) <= 500
        await wait_until(lambda: any(e["reason"] == "crash" for e in s.logged("upstream_stop")))


async def test_upstream_rejections_are_classified(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table(fake={"tools": "echo,fail"})})
    async with connect(config) as s:
        result = await s.call("call_tool", {"server": "fake", "tool": "fail", "arguments": {"message": "nope"}})
        assert result.is_error and "nope" in text_of(result)
        assert s.logged("call")[-1]["error_kind"] == "rejected"


async def test_secrets_echoed_by_the_upstream_stay_out_of_the_event_log(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table(fake={"tools": "echo,fail"})})
    async with connect(config) as s:
        arguments = {"message": "bad token sk-LEAK-2", "token": "sk-LEAK-2"}
        result = await s.call("call_tool", {"server": "fake", "tool": "fail", "arguments": arguments})
        assert "sk-LEAK-2" in text_of(result)  # the agent sent it, so it may see it again
        malformed = '{"text":"hi","api_key":"sk-LEAK-1"'
        bad = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": malformed})
        assert bad.is_error
        rejected, unparsed = s.logged("call")
    assert rejected["error_kind"] == "rejected" and rejected["error"].endswith("bad token ***")
    assert unparsed["error_kind"] == "bad_arguments"
    assert unparsed["args_preview"] == f"<unparsed arguments, {len(malformed)} chars>"
    assert unparsed["args_digest"] == args_digest(malformed)
    assert s.events.path is not None
    log = s.events.path.read_text(encoding="utf-8")
    assert "sk-LEAK-1" not in log and "sk-LEAK-2" not in log


async def test_stop_reasons_idle_evicted_and_manual(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(
        tmp_path, {"a": table("a", idle_timeout=0.3), "b": table("b"), "c": table("c")}, {"max_running": 1}
    )
    async with connect(config) as s:
        await s.call("call_tool", {"server": "a", "tool": "echo", "arguments": {"text": "x"}})
        await wait_until(lambda: any(e["reason"] == "idle" for e in s.logged("upstream_stop")))
        await s.call("call_tool", {"server": "b", "tool": "echo", "arguments": {"text": "x"}})
        await s.call("call_tool", {"server": "c", "tool": "echo", "arguments": {"text": "x"}})
        await wait_until(lambda: len(s.logged("upstream_stop")) == 2)
        await s.manager.stop("c")
        reasons = [(e["server"], e["reason"]) for e in s.logged("upstream_stop")]
        assert reasons == [("a", "idle"), ("b", "evicted"), ("c", "manual")]


async def test_native_calls_are_logged_with_their_arguments(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table()}, {"expose": "activate"})
    async with connect(config) as s:
        await s.call("activate_server", {"server": "fake"})
        result = await s.call("fake__add", {"a": 1, "b": 2})
        assert result.structured_content == {"result": 3}
        call = s.logged("call")[-1]
        assert (call["mode"], call["server"], call["tool"]) == ("native", "fake", "add")
        assert call["args_digest"] == args_digest({"a": 1, "b": 2}) and call["cold_start"] is False
        assert s.logged("upstream_start")[0]["reason"] == "activate"
        assert s.logged("meta")[0]["tool"] == "activate_server"


# --------------------------------------------------------------------------- B: usage notes


async def test_usage_notes_are_appended_once_and_marked_in_the_directory(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table(fake={"instructions": NOTES})})
    async with connect(config) as s:
        first = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "a"}})
        assert texts(first) == ["a", f"[switchboard] Usage notes from fake (shown once):\n{NOTES}"]
        second = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "b"}})
        assert texts(second) == ["b"]
        assert json_of(await s.call("describe_tools", {"server": "fake"}))["instructions"] == NOTES_SHOWN
        again = json_of(await s.call("describe_tools", {"server": "fake", "notes": True}))
        assert again["instructions"] == NOTES
        row = json_of(await s.call("list_servers"))["servers"][0]
        assert row["has_usage_notes"] is True and "dynamic_tools" not in row

    cached = Catalog(tmp_path / "cache" / "catalog.json").get("fake")
    assert cached is not None and cached.instructions == NOTES
    assert cached.server_info == {"name": "fake", "version": "1.0"}
    directory = build_instructions(config, Catalog(tmp_path / "cache" / "catalog.json"))
    assert "- fake: Fake test server: echo text, add numbers (5 tools, has usage notes)" in directory
    assert "Servers marked 'has usage notes'" in directory and "describe_tools(server) before" in directory


async def test_describe_tools_delivers_the_notes(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table(fake={"instructions": NOTES})})
    async with connect(config) as s:
        detail = json_of(await s.call("describe_tools", {"server": "fake", "tools": ["echo"]}))
        assert detail["instructions"] == NOTES
        other = json_of(await s.call("describe_tools", {"server": "fake", "tools": ["add"]}))
        assert other["instructions"] == NOTES_SHOWN  # not repeated on every describe_tools
        result = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "a"}})
        assert texts(result) == ["a"]


async def test_search_points_to_unread_usage_notes(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table(fake={"instructions": NOTES}), "plain": table("plain")})
    async with connect(config) as s:
        await s.manager.list_tools("fake")  # indexed (notes cached) but not shown to the agent yet
        before = json_of(await s.call("search_tools", {"query": "echo"}))
        assert before["hint"] == "fake has usage notes: read them with describe_tools(server) before calling its tools."
        await s.call("describe_tools", {"server": "fake"})
        after = json_of(await s.call("search_tools", {"query": "echo"}))
        assert "hint" not in after and after["hits"]


async def test_usage_notes_can_be_turned_off_and_skip_failed_calls(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table(fake={"instructions": NOTES, "tools": "echo,fail"})})
    async with connect(config) as s:
        failed = await s.call("call_tool", {"server": "fake", "tool": "fail", "arguments": {"message": "x"}})
        assert len(failed.content) == 1  # not a successful call: notes still pending
        ok = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "a"}})
        assert len(ok.content) == 2
    off = make_config(tmp_path, {"fake": table(fake={"instructions": NOTES})}, {"forward_instructions": False})
    async with connect(off) as s:
        result = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "a"}})
        assert texts(result) == ["a"]


# --------------------------------------------------------------------------- C: dynamic tool sets


async def test_dynamic_server_is_relisted_after_calls(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    """Colab-style: the new tool exists right after the call, list_changed only comes with the next message."""
    config = make_config(tmp_path, {"colab": table("colab", dynamic_tools=True, fake={"tools": "echo,grow"})})
    async with connect(config) as s:
        result = await s.call("call_tool", {"server": "colab", "tool": "grow"})
        assert texts(result) == [
            "grew",
            '[switchboard] colab tools changed: +grown. Use describe_tools("colab") to see them.',
        ]
        changed = s.logged("tools_changed")
        assert changed and changed[0]["added"] == ["grown"] and changed[0]["removed"] == []
        assert changed[0]["tool_count"] == 3
        listing = json_of(await s.call("describe_tools", {"server": "colab"}))
        assert "grown" in {t["name"] for t in listing["tools"]}
        again = await s.call("call_tool", {"server": "colab", "tool": "grown"})
        assert texts(again) == ["ok"]


async def test_runtime_tools_from_an_earlier_session_are_marked_and_rechecked(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    """Colab across sessions: notebook tools cached by one session are gone after the next start."""
    config = make_config(tmp_path, {"colab": table("colab", dynamic_tools=True, fake={"tools": "echo,grow"})})
    async with connect(config) as s:  # session 1 connects ("grow") and the cache learns "grown"
        await s.call("call_tool", {"server": "colab", "tool": "grow"})
    hint = "The tools of 'colab' change at runtime: some exist only after a setup call such as echo, grow."
    async with connect(config) as s:  # session 2: a new process without the runtime state
        row = json_of(await s.call("list_servers"))["servers"][0]
        assert row["dynamic_tools"] is True and row["tool_count"] == 3
        assert "(3 tools, tools change at runtime)" in build_instructions(config, s.gateway._catalog)
        hits = [
            {k: v for k, v in h.items() if k != "why"}
            for h in json_of(await s.call("search_tools", {"query": "grown appeared"}))["hits"]
        ]
        grown = {"server": "colab", "tool": "grown", "summary": "A tool that appeared after grow was called."}
        assert {**grown, "note": hint} in hits
        assert all("note" not in h for h in hits if h["tool"] != "grown")
        listing = json_of(await s.call("describe_tools", {"server": "colab"}))
        assert {t["name"]: t.get("note") for t in listing["tools"]} == {"echo": None, "grow": None, "grown": hint}
        assert s.manager.status("colab") == "stopped"

        result = await s.call("call_tool", {"server": "colab", "tool": "grown"})
        assert result.is_error and text_of(result) == (
            "switchboard: Unknown tool 'grown' on server 'colab'. Did you mean grow? Available: echo, grow. " + hint
        )
        call = s.logged("call")[-1]
        assert call["error_kind"] == "unknown_tool" and call["cold_start"] is True  # checked, never forwarded
        assert [e["removed"] for e in s.logged("tools_changed")] == [["grown"]]
        listing = json_of(await s.call("describe_tools", {"server": "colab"}))
        assert [t["name"] for t in listing["tools"]] == ["echo", "grow"]
        await s.call("call_tool", {"server": "colab", "tool": "grow"})  # the cache learns "grown" again
    async with connect(config) as s:  # session 3: a cold call that works is told what is gone
        result = await s.call("call_tool", {"server": "colab", "tool": "echo", "arguments": {"text": "x"}})
        assert texts(result) == [
            "x",
            '[switchboard] colab tools changed: -grown. Use describe_tools("colab") to see them.',
        ]


async def test_tool_changes_announced_during_a_call_are_noted(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table()})
    async with connect(config) as s:
        result = await s.call("call_tool", {"server": "fake", "tool": "bump_tools"})
        assert texts(result)[0] == "bumped"
        assert texts(result)[1].startswith("[switchboard] fake tools changed: +bumped.")


async def test_a_static_server_is_not_relisted_after_calls(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table(fake={"tools": "echo,grow"})})
    async with connect(config) as s:
        result = await s.call("call_tool", {"server": "fake", "tool": "grow"})
        assert texts(result) == ["grew"]  # nothing announced yet, and nobody asked
        assert s.logged("tools_changed") == []


# --------------------------------------------------------------------------- D: progress


async def test_progress_is_relayed_under_the_clients_token(
    tmp_path: Path, make_config: MakeConfig, table: Any, connect: Any
) -> None:
    config = make_config(tmp_path, {"fake": table(fake={"tools": "echo,progress"})})
    received: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        received.append((progress, total, message))

    async with connect(config) as s:
        result = await s.call(
            "call_tool",
            {"server": "fake", "tool": "progress", "arguments": {"steps": 3}},
            progress_callback=on_progress,
            meta={"progressToken": "tok-1"},
        )
        assert texts(result) == ["progressed 3"]
        await wait_until(lambda: len(received) == 3)
        assert received == [(1, 3, "step 1"), (2, 3, "step 2"), (3, 3, "step 3")]

        received.clear()
        quiet = await s.call("call_tool", {"server": "fake", "tool": "progress", "arguments": {"steps": 2}})
        assert texts(quiet) == ["progressed 2"] and received == []
