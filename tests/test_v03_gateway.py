"""v0.3 gateway runtime: pins, spooled/detached results, search surface, breaker, elicitation, resources."""

from __future__ import annotations

import json
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import mcp_types as types
import pytest
import tomlkit
from mcp import Client
from mcp.client.session import ClientRequestContext

from mcp_switchboard.catalog import Catalog, ToolEntry
from mcp_switchboard.config import Config, load_config
from mcp_switchboard.events import RESULT_META_KEY, CallTrace, EventLog
from mcp_switchboard.gateway import Gateway, _schema_tokens, build_instructions
from mcp_switchboard.spool import (
    PAGE_BYTES,
    PageRangeError,
    Spool,
    _split_text,
    page_of,
    paginate,
    spool_dir,
)
from mcp_switchboard.upstream import UpstreamManager

from .conftest import FakeServerCmd

pytestmark = pytest.mark.anyio

ElicitFn = Callable[[ClientRequestContext, types.ElicitRequestParams], Any]


def texts(result: types.CallToolResult) -> list[str]:
    return [b.text for b in result.content if isinstance(b, types.TextContent)]


def json_of(result: types.CallToolResult) -> Any:
    assert not result.is_error, texts(result)
    return json.loads(texts(result)[0])


def lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.fixture
def marker(tmp_path: Path) -> Path:
    return tmp_path / "marker.txt"


@pytest.fixture
def table(fake_server_cmd: FakeServerCmd, marker: Path) -> Callable[..., dict[str, Any]]:
    def build(name: str = "fake", *, fake: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        command, args = fake_server_cmd(name, marker_file=marker, **(fake or {}))
        return {"description": f"Fake {name}: echo text, add numbers", "command": command, "args": args, **extra}

    return build


def write_config(
    tmp_path: Path,
    servers: dict[str, dict[str, Any]],
    settings: dict[str, Any] | None = None,
    *,
    pin: list[str] | None = None,
) -> Config:
    data: dict[str, Any] = {}
    if pin is not None:
        data["pin"] = pin
    if settings:
        data["settings"] = settings
    data["servers"] = servers
    path = tmp_path / "config.toml"
    path.write_text(tomlkit.dumps(data), encoding="utf-8")
    return load_config(path)


def cache_tools(catalog: Catalog, config: Config, name: str, tools: list[str]) -> None:
    entries = [ToolEntry(name, t, f"The {t} tool.", {"type": "object", "properties": {"x": {}}}) for t in tools]
    catalog.update(name, config.servers[name].fingerprint(), entries)


@dataclass
class Session:
    client: Client
    manager: UpstreamManager
    gateway: Gateway
    events: EventLog
    catalog: Catalog

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> types.CallToolResult:
        return await self.client.call_tool(name, arguments)

    async def tool_names(self) -> set[str]:
        return {t.name for t in (await self.client.list_tools(cache_mode="refresh")).tools}

    def logged(self, event: str) -> list[dict[str, Any]]:
        path = self.events.path
        if path is None or not path.exists():
            return []
        return [e for line in lines(path) if (e := json.loads(line))["event"] == event]


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    return Catalog(tmp_path / "cache" / "catalog.json")


@pytest.fixture
def connect(tmp_path: Path, catalog: Catalog) -> Callable[..., Any]:
    @asynccontextmanager
    async def opener(
        config: Config, *, elicitation: ElicitFn | None = None, mode: str = "legacy"
    ) -> AsyncIterator[Session]:
        events = EventLog(tmp_path / "events")
        gateway: Gateway | None = None

        async def on_tools_changed(server: str) -> None:
            assert gateway is not None
            await gateway.upstream_tools_changed(server)

        async with UpstreamManager(
            config, catalog, log_dir=tmp_path / "logs", on_tools_changed=on_tools_changed, events=events
        ) as manager:
            gateway = Gateway(config, manager, catalog, events=events)
            async with Client(gateway.server, mode=mode, elicitation_callback=elicitation) as client:
                yield Session(client, manager, gateway, events, catalog)

    return opener


async def wait_until(predicate: Callable[[], bool], timeout: float = 15.0) -> None:
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.05)


# --------------------------------------------------------------------------- 1. pins


async def test_pinned_tools_are_listed_from_the_cache_without_spawning(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog, marker: Path
) -> None:
    config = write_config(
        tmp_path, {"fake": table(), "other": table("other"), "cold": table("cold")}, pin=["fake__echo", "other", "cold"]
    )
    cache_tools(catalog, config, "fake", ["echo", "add"])
    cache_tools(catalog, config, "other", ["ping", "pong"])  # "cold" has no cache: its pin is skipped
    async with connect(config) as s:
        listed = {t.name: t for t in (await s.client.list_tools()).tools}
        assert {"fake__echo", "other__ping", "other__pong"} <= set(listed)
        assert "fake__add" not in listed and not any(n.startswith("cold__") for n in listed)
        assert listed["fake__echo"].description == "[fake] The echo tool."
        assert lines(marker) == []
        result = await s.call("fake__echo", {"text": "pinned"})  # spawns lazily
        assert texts(result)[0] == "pinned"
        assert len(lines(marker)) == 1
        assert s.logged("call")[-1]["mode"] == "native"


async def test_pins_in_activate_mode_follow_the_catalog(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog
) -> None:
    config = write_config(tmp_path, {"fake": table()}, {"expose": "activate"}, pin=["fake"])
    async with connect(config) as s:
        assert not any(n.startswith("fake__") for n in await s.tool_names())  # nothing cached yet
        await s.call("describe_tools", {"server": "fake"})  # indexes: the pin now resolves
        assert {"fake__echo", "fake__add", "fake__bump_tools"} <= await s.tool_names()


# --------------------------------------------------------------------------- 2. spool


def test_paginate_splits_text_on_lines_and_gives_media_their_own_page() -> None:
    text = "".join(f"line {i:05d}\n" for i in range(3000))  # ~33 KB
    image = types.ImageContent(data="aGk=", mime_type="image/png")
    result = types.CallToolResult(content=[types.TextContent(text=text), image, types.TextContent(text="tail")])
    pages = paginate(result)
    assert pages[-2] == [image] and pages[-1] == [types.TextContent(text="tail")]
    text_pages = [p[0].text for p in pages[:-2] if isinstance(p[0], types.TextContent)]
    assert "".join(text_pages) == text
    assert all(len(t.encode()) <= PAGE_BYTES and t.endswith("\n") for t in text_pages)
    blocks, count = page_of(result, 1)
    assert count == len(pages) and texts(types.CallToolResult(content=blocks))[-1] == f"[switchboard] page 1/{count}"
    with pytest.raises(ValueError):
        page_of(result, count + 1)
    structured = types.CallToolResult(content=[], structured_content={"a": 1})
    assert json.loads(paginate(structured)[0][0].text) == {"a": 1}  # type: ignore[union-attr]


def test_spool_roundtrip_and_purge(tmp_path: Path) -> None:
    spool = Spool(tmp_path / "spool", ttl_hours=1)
    call_id = "ab" * 16
    result = types.CallToolResult(content=[types.TextContent(text="x")], is_error=True)
    assert spool.write(call_id, "s", "t", result) == 1
    read = spool.read_page(call_id, 1)
    assert read is not None and read.blocks == result.content and read.is_error and read.pages == 1
    assert (read.server, read.tool) == ("s", "t")
    with pytest.raises(PageRangeError):
        spool.read_page(call_id, 2)
    assert spool.read_page("cd" * 16, 1) is None and spool.read_page("../evil", 1) is None
    old = time.time() - 7200
    os.utime(spool.path(call_id), (old, old))
    assert spool.purge() == 1 and spool.read_page(call_id, 1) is None


async def test_large_results_are_spooled_and_paged(tmp_path: Path, table: Any, connect: Any) -> None:
    config = write_config(tmp_path, {"fake": table(fake={"tools": "echo,big,image"})}, {"result_budget_bytes": 4096})
    async with connect(config) as s:
        small = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "hi"}})
        assert texts(small) == ["hi"] and "spooled" not in small.meta[RESULT_META_KEY]  # type: ignore[index]

        big = await s.call("call_tool", {"server": "fake", "tool": "big", "arguments": {"lines": 2000}})
        meta = big.meta[RESULT_META_KEY]  # type: ignore[index]
        assert meta["spooled"] is True and big.structured_content is None and not big.is_error
        notice = texts(big)[0]
        call_id = meta["call_id"]
        assert notice.startswith("[switchboard] Result too large (") and f'get_result(call_id="{call_id}"' in notice
        assert "line 000000 of a big result" in notice and len(notice) < 2600
        assert (spool_dir() / f"{call_id}.json").exists()

        pages, collected, page = None, "", 1
        while pages is None or page <= pages:
            fetched = await s.call("get_result", {"call_id": call_id, "page": page})
            entry = fetched.meta[RESULT_META_KEY]  # type: ignore[index]
            pages = entry["pages"]
            assert entry["status"] == "done" and texts(fetched)[-1] == f"[switchboard] page {page}/{pages}"
            collected += texts(fetched)[0]
            page += 1
        text = "".join(f"line {i:06d} of a big result\n" for i in range(2000))
        assert collected == text + json.dumps({"lines": 2000}, indent=1)  # structuredContent on its own last page
        bad = await s.call("get_result", {"call_id": call_id, "page": pages + 1})
        assert bad.is_error

        call = [e for e in s.logged("call") if e["tool"] == "big"][0]
        assert call["spooled"] is True and call["result_pages"] == pages and call["detached"] is False
        assert [e for e in s.logged("call") if e["tool"] == "echo"][0]["result_pages"] == 1
        fetches = s.logged("result_fetch")
        assert fetches[0] == {**fetches[0], "call_id": call_id, "server": "fake", "tool": "big", "page": 1}
        assert fetches[0]["status"] == "done"


async def test_get_result_unknown_call_id(tmp_path: Path, table: Any, connect: Any) -> None:
    config = write_config(tmp_path, {"fake": table()})
    async with connect(config) as s:
        answer = json_of(await s.call("get_result", {"call_id": "f" * 32}))
        assert answer["status"] == "unknown"
        assert s.logged("result_fetch")[0]["status"] == "unknown"


# --------------------------------------------------------------------------- 3. detached calls


async def test_detached_call_runs_in_the_background(tmp_path: Path, table: Any, connect: Any) -> None:
    config = write_config(tmp_path, {"fake": table()}, {"detach_max": 1})
    async with connect(config) as s:
        accepted = json_of(
            await s.call("call_tool", {"server": "fake", "tool": "slow", "arguments": {"seconds": 1}, "detach": True})
        )
        assert accepted["status"] == "accepted"
        call_id = accepted["call_id"]
        pending = json_of(await s.call("get_result", {"call_id": call_id}))
        assert pending["status"] == "pending" and pending["tool"] == "slow" and "elapsed_s" in pending
        busy = await s.call("call_tool", {"server": "fake", "tool": "echo", "text": "x", "detach": True})
        assert busy.is_error and "too many detached calls" in texts(busy)[0]
        await wait_until(lambda: s.gateway._jobs[call_id].status != "pending")
        done = await s.call("get_result", {"call_id": call_id})
        assert texts(done)[0] == "done" and done.meta[RESULT_META_KEY]["call_id"] == call_id  # type: ignore[index]
        call = [e for e in s.logged("call") if e["tool"] == "slow"][0]
        assert call["detached"] is True and call["args_preview"] == '{"seconds":1}'  # "detach" is not an argument


async def test_detached_large_result_is_spooled(tmp_path: Path, table: Any, connect: Any) -> None:
    config = write_config(tmp_path, {"fake": table(fake={"tools": "big"})}, {"result_budget_bytes": 2048})
    async with connect(config) as s:
        call_id = json_of(
            await s.call("call_tool", {"server": "fake", "tool": "big", "arguments": {"lines": 500}, "detach": True})
        )["call_id"]
        await wait_until(lambda: s.gateway._jobs[call_id].status != "pending")
        first = await s.call("get_result", {"call_id": call_id})
        entry = first.meta[RESULT_META_KEY]  # type: ignore[index]
        assert entry["pages"] > 1 and texts(first)[0].startswith("line 000000")
        assert s.logged("call")[0]["spooled"] is True and s.logged("call")[0]["detached"] is True


async def test_detached_bad_request_fails_right_away(tmp_path: Path, table: Any, connect: Any) -> None:
    config = write_config(tmp_path, {"fake": table()})
    async with connect(config) as s:
        result = await s.call("call_tool", {"server": "nope", "tool": "echo", "detach": True})
        assert result.is_error and "not a known server" in texts(result)[0]


# --------------------------------------------------------------------------- 4. search surface


async def test_search_reports_confidence_why_and_schema(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog
) -> None:
    config = write_config(tmp_path, {"fake": table()})
    catalog.update(
        "fake",
        config.servers["fake"].fingerprint(),
        [
            ToolEntry(
                "fake", "take_screenshot", "Take a screenshot of the page.", {"type": "object", "required": ["url"]}
            ),
            ToolEntry("fake", "add", "Add two numbers.", {"type": "object"}),
        ],
    )
    async with connect(config) as s:
        found = json_of(await s.call("search_tools", {"query": "take screenshot", "with_schema": True}))
        assert found["confidence"] == "confident"
        top = found["hits"][0]
        assert top["tool"] == "take_screenshot" and top["why"] and top["required"] == ["url"]
        assert top["input_schema"]["required"] == ["url"]
        assert all("input_schema" not in h for h in found["hits"][1:])
        plain = json_of(await s.call("search_tools", {"query": "take screenshot"}))
        assert "input_schema" not in plain["hits"][0]
        none = json_of(await s.call("search_tools", {"query": "zebra giraffe"}))
        assert none["confidence"] == "no_match" and none["hits"] == []


# --------------------------------------------------------------------------- 6. circuit breaker


async def test_breaker_opens_after_failed_starts_and_closes_after_cooldown(
    tmp_path: Path, table: Any, connect: Any, marker: Path
) -> None:
    flag = tmp_path / "broken"
    flag.write_text("x")
    config = write_config(
        tmp_path,
        {"fake": table(fake={"fail_while": flag})},
        {"breaker_failures": 2, "breaker_cooldown": 1.5},
    )
    echo = {"server": "fake", "tool": "echo", "arguments": {"text": "hi"}}
    async with connect(config) as s:
        for _ in range(2):
            failed = await s.call("call_tool", echo)
            assert failed.is_error and "failed to start" in texts(failed)[0]
        assert len(lines(marker)) == 2
        fast = await s.call("call_tool", echo)
        assert fast.is_error and "paused after 2 failed starts" in texts(fast)[0]
        assert "missing credentials" in texts(fast)[0]  # the last start error
        assert len(lines(marker)) == 2  # failed fast: no spawn
        described = await s.call("describe_tools", {"server": "fake"})
        assert described.is_error and "paused" in texts(described)[0]
        row = json_of(await s.call("list_servers"))["servers"][0]
        assert row["breaker"] == "open" and 1 <= row["retry_in_s"] <= 2
        assert s.logged("call")[-1]["error_kind"] == "breaker_open"
        opened = s.logged("breaker_open")
        assert len(opened) == 1 and opened[0]["failures"] == 2 and opened[0]["cooldown_s"] == 1.5

        flag.unlink()
        await anyio.sleep(1.6)  # half-open: one start goes through and succeeds
        assert texts(await s.call("call_tool", echo)) == ["hi"]
        assert s.logged("breaker_close") and s.logged("breaker_close")[0]["server"] == "fake"
        assert "breaker" not in json_of(await s.call("list_servers"))["servers"][0]


async def test_breaker_reopens_when_the_half_open_start_fails(tmp_path: Path, table: Any, connect: Any) -> None:
    flag = tmp_path / "broken"
    flag.write_text("x")
    config = write_config(
        tmp_path, {"fake": table(fake={"fail_while": flag})}, {"breaker_failures": 1, "breaker_cooldown": 0.5}
    )
    async with connect(config) as s:
        await s.call("call_tool", {"server": "fake", "tool": "echo", "text": "a"})
        await anyio.sleep(0.6)
        retry = await s.call("call_tool", {"server": "fake", "tool": "echo", "text": "a"})
        assert "failed to start" in texts(retry)[0]
        assert len(s.logged("breaker_open")) == 2 and s.gateway._manager.breaker("fake") is not None


# --------------------------------------------------------------------------- 7. elicitation


async def test_elicitation_is_relayed_to_a_capable_client(tmp_path: Path, table: Any, connect: Any) -> None:
    asked: list[str] = []

    async def answer(context: ClientRequestContext, params: types.ElicitRequestParams) -> types.ElicitResult:
        asked.append(params.message)
        return types.ElicitResult(action="accept", content={"answer": "42"})

    config = write_config(tmp_path, {"fake": table(fake={"tools": "ask"})})
    async with connect(config, elicitation=answer) as s:
        result = await s.call("call_tool", {"server": "fake", "tool": "ask", "arguments": {"question": "Meaning?"}})
        assert texts(result) == ['accept: {"answer": "42"}'] and asked == ["Meaning?"]
        assert s.logged("elicitation") == [
            {**s.logged("elicitation")[0], "server": "fake", "tool": "ask", "action": "accept"}
        ]


async def test_elicitation_is_not_advertised_without_client_support(tmp_path: Path, table: Any, connect: Any) -> None:
    config = write_config(tmp_path, {"fake": table(fake={"tools": "ask"})})
    async with connect(config) as s:
        result = await s.call("call_tool", {"server": "fake", "tool": "ask", "arguments": {"question": "?"}})
        assert texts(result) == ["elicitation unsupported"]
        reply = await s.gateway._relay_elicitation(
            "fake", types.ElicitRequestFormParams(message="?", requested_schema={"type": "object", "properties": {}})
        )
        assert isinstance(reply, types.ErrorData)
        assert s.logged("elicitation")[0]["action"] == "unsupported"


# --------------------------------------------------------------------------- 8. resources & prompts


async def test_resources_and_prompts(tmp_path: Path, table: Any, connect: Any, catalog: Catalog) -> None:
    config = write_config(
        tmp_path, {"fake": table(fake={"resources": True}), "plain": table("plain")}, {"result_budget_bytes": 8192}
    )
    async with connect(config) as s:
        listing = json_of(await s.call("list_resources", {"server": "fake"}))
        assert [r["uri"] for r in listing["resources"]] == ["mem://readme", "mem://big", "mem://pixel"]
        assert listing["resources"][0] == {
            "uri": "mem://readme",
            "name": "readme",
            "description": "Read me first.",
            "mimeType": "text/plain",
        }
        assert listing["resource_templates"] == [
            {"uriTemplate": "mem://item/{id}", "name": "item", "description": "One item by id."}
        ]
        assert listing["prompts"][0]["name"] == "greet"
        assert listing["prompts"][0]["arguments"] == [
            {"name": "name", "description": "Who to greet.", "required": True}
        ]

        described = json_of(await s.call("describe_tools", {"server": "fake"}))
        assert described["resource_count"] == 4 and described["prompt_count"] == 1
        row = json_of(await s.call("list_servers"))["servers"][0]
        assert row["has_resources"] is True and row["has_prompts"] is True
        assert "has resources/prompts" in build_instructions(config, catalog)

        readme = await s.call("read_resource", {"server": "fake", "uri": "mem://item/7"})
        assert texts(readme) == ["item 7"]
        pixel = await s.call("read_resource", {"server": "fake", "uri": "mem://pixel"})
        assert isinstance(pixel.content[0], types.ImageContent)
        big = await s.call("read_resource", {"server": "fake", "uri": "mem://big"})
        assert texts(big)[0].startswith("[switchboard] Result too large")
        call_id = texts(big)[0].split('call_id="')[1].split('"')[0]
        page = await s.call("get_result", {"call_id": call_id, "page": 2})
        assert texts(page)[0].startswith("resource line") and page.meta[RESULT_META_KEY]["page"] == 2  # type: ignore[index]
        assert s.logged("result_fetch")[-1]["tool"] == "read_resource"
        missing = await s.call("read_resource", {"server": "fake", "uri": "mem://nope"})
        assert missing.is_error and "unknown resource" in texts(missing)[0]

        prompt = json_of(
            await s.call("get_prompt", {"server": "fake", "prompt": "greet", "arguments": {"name": "Ada"}})
        )
        assert prompt["description"] == "Greeting"
        assert prompt["messages"] == [{"role": "user", "content": {"type": "text", "text": "Say hello to Ada."}}]

        plain = json_of(await s.call("list_resources", {"server": "plain"}))
        assert "resources" not in plain and "offers no resources" in plain["note"]

        metas = {e["tool"] for e in s.logged("meta")}
        assert {"list_resources", "read_resource", "get_prompt"} <= metas


# --------------------------------------------------------------------------- 10 + instructions


def test_schema_tokens_and_instructions(tmp_path: Path, table: Any, catalog: Catalog) -> None:
    servers = {f"server{i}": {**table(f"server{i}"), "description": "x" * 150} for i in range(40)}
    config = write_config(tmp_path, servers)
    for name in list(servers)[:5]:
        cache_tools(catalog, config, name, ["alpha", "beta", "gamma"])
    tokens = _schema_tokens(config, catalog)
    assert tokens is not None and tokens["eager"] > 0 and tokens["lazy"] > 0
    text = build_instructions(config, catalog)
    assert len(text) <= 2500 and "get_result(call_id" in text and "detach=true" in text


# --------------------------------------------------------------------------- spool, elicitation and detach corner cases


async def test_native_call_with_output_schema_keeps_structured_content(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog
) -> None:
    """a pinned tool with an outputSchema must keep structuredContent even when over budget."""
    config = write_config(tmp_path, {"fake": table()}, {"result_budget_bytes": 40}, pin=["fake__add"])
    async with connect(config) as s:
        await s.call("describe_tools", {"server": "fake"})  # index, so the pin resolves next time
    async with connect(config) as s:
        listed = {t.name: t for t in (await s.client.list_tools()).tools}
        assert listed["fake__add"].output_schema is not None
        result = await s.call("fake__add", {"a": 1, "b": 2})  # the SDK client raises without structuredContent
        assert result.structured_content == {"result": 3} and texts(result) == ["3"]
        # Unstructured content still over budget: only it is spooled; structuredContent stays inline.
        big = types.CallToolResult(content=[types.TextContent(text="z" * 500)], structured_content={"result": 3})
        trace = CallTrace("fake", "add", "native", {"a": 1, "b": 2})
        final, pages = await s.gateway._spool_if_large(trace, big)
        assert pages == 1 and final.structured_content == {"result": 3}
        assert texts(final)[0].startswith("[switchboard] Result too large")
        page = s.gateway._spool.read_page(trace.call_id, 1)
        assert page is not None and texts(types.CallToolResult(content=page.blocks)) == ["z" * 500]
        # The same tool through call_tool has no outputSchema contract: structuredContent is spooled.
        final, pages = await s.gateway._spool_if_large(CallTrace("fake", "add", "call_tool", {}), big)
        assert pages == 2 and final.structured_content is None


def test_structured_content_is_paged_after_text() -> None:
    """structuredContent alongside text is not lost, unless a text block already is that JSON."""
    rows = {"rows": [{"id": i} for i in range(3)]}
    result = types.CallToolResult(content=[types.TextContent(text="Found 3 rows")], structured_content=rows)
    pages = paginate(result)
    assert [p[0].text for p in pages] == ["Found 3 rows", json.dumps(rows, indent=1)]  # type: ignore[union-attr]
    duplicate = types.CallToolResult(content=[types.TextContent(text=json.dumps(rows))], structured_content=rows)
    assert len(paginate(duplicate)) == 1


def test_split_text_is_linear_and_respects_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """one 8 MB line pages in well under a second; pieces are whole characters, newline-preferred."""
    line = "é" * (4 * 1024 * 1024)  # 8 MB of 2-byte characters, no newline
    started = time.perf_counter()
    pieces = _split_text(line)
    assert time.perf_counter() - started < 1.0
    assert "".join(pieces) == line and all(len(p.encode()) <= PAGE_BYTES for p in pieces)
    emoji = "a" * (PAGE_BYTES - 1) + "\U0001f600" * 5000
    pieces = _split_text(emoji)
    assert "".join(pieces) == emoji and all(len(p.encode()) <= PAGE_BYTES for p in pieces)
    crlf = ("x" * (PAGE_BYTES - 10) + "\r\n") * 3
    assert all(p.endswith("\r\n") for p in _split_text(crlf))
    lone = "x" * 10 + "\ud800"  # a lone surrogate from upstream JSON survives the spool
    spool = Spool(tmp_path / "spool")
    call_id = "ef" * 16
    big = types.CallToolResult(content=[types.TextContent(text=line + lone)])
    started = time.perf_counter()
    pages = spool.write(call_id, "s", "t", big, budget=4096)
    assert time.perf_counter() - started < 3.0
    # Pages are computed once, at spool time: reading one never paginates again.
    monkeypatch.setattr("mcp_switchboard.spool.paginate", lambda *a, **k: pytest.fail("re-paginated"))
    last = spool.read_page(call_id, pages)
    assert last is not None and last.pages == pages
    assert texts(types.CallToolResult(content=last.blocks))[0].endswith(lone)


def test_oversized_media_blocks_become_descriptions() -> None:
    """a non-text block larger than the budget is described, an embedded text resource paged."""
    image = types.ImageContent(data="A" * 10_000, mime_type="image/png")
    small = types.ImageContent(data="aGk=", mime_type="image/png")
    resource = types.EmbeddedResource(
        resource=types.TextResourceContents(uri="mem://log", mime_type="text/plain", text="log line\n" * 2000)
    )
    pages = paginate(types.CallToolResult(content=[image, small, resource]), budget=4096)
    first = pages[0][0]
    assert isinstance(first, types.TextContent) and "image block of" in first.text and "image/png" in first.text
    assert pages[1] == [small]
    rest = "".join(p[0].text for p in pages[2:])  # type: ignore[union-attr]
    assert rest.startswith("[switchboard] resource mem://log") and rest.count("log line") == 2000
    assert all(len(json.dumps(b.model_dump(mode="json")).encode()) < 12_000 for p in pages for b in p)


async def test_modern_clients_get_no_elicitation_relay(tmp_path: Path, table: Any, connect: Any) -> None:
    """a 2026-07-28 connection cannot carry server->client requests: upstreams must not elicit."""

    async def answer(context: ClientRequestContext, params: types.ElicitRequestParams) -> types.ElicitResult:
        raise AssertionError("not reachable on the modern protocol")

    config = write_config(tmp_path, {"fake": table(fake={"tools": "ask"})})
    async with connect(config, elicitation=answer, mode="auto") as s:
        result = await s.call("call_tool", {"server": "fake", "tool": "ask", "arguments": {"question": "?"}})
        assert texts(result) == ["elicitation unsupported"]
        assert s.manager.advertise_elicitation is False


async def test_detached_results_are_dropped_after_fetch_and_capped(tmp_path: Path, table: Any, connect: Any) -> None:
    """a delivered (unspooled) result is not kept; finished jobs are capped at 4 x detach_max."""
    config = write_config(tmp_path, {"fake": table()}, {"detach_max": 1})
    async with connect(config) as s:
        call_ids = []
        for i in range(6):
            accepted = json_of(
                await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": f"t{i}"}, "detach": True})
            )
            call_ids.append(accepted["call_id"])
            await wait_until(lambda: s.gateway._jobs[call_ids[-1]].status != "pending")
        assert set(s.gateway._jobs) == set(call_ids[2:])  # the oldest finished ones were dropped
        assert json_of(await s.call("get_result", {"call_id": call_ids[0]}))["status"] == "unknown"
        first = await s.call("get_result", {"call_id": call_ids[-1]})
        assert texts(first)[0] == "t5" and s.gateway._jobs[call_ids[-1]].result is None
        again = json_of(await s.call("get_result", {"call_id": call_ids[-1]}))
        assert again["status"] == "done" and "already returned" in again["note"]


async def test_error_results_are_scrubbed_before_spooling(tmp_path: Path, table: Any, connect: Any) -> None:
    """secrets in an error result's text never reach the spool file."""
    config = write_config(tmp_path, {"fake": table()}, {"result_budget_bytes": 256})
    async with connect(config) as s:
        secret = "hunter2-very-secret-value"
        error = types.CallToolResult(
            content=[types.TextContent(text=f"auth failed for {secret}; Authorization: Bearer abcdef123456\n" * 20)],
            is_error=True,
        )
        trace = CallTrace("fake", "echo", "call_tool", {"api_key": secret})
        final, pages = await s.gateway._spool_if_large(trace, error)
        assert pages is not None and final.is_error
        stored = s.gateway._spool.path(trace.call_id).read_text(encoding="utf-8")
        assert secret not in stored and "abcdef123456" not in stored and "auth failed" in stored
        assert secret not in texts(final)[0]


async def test_elicitation_relay_is_bounded_by_the_call(tmp_path: Path, table: Any, connect: Any) -> None:
    """a client that never answers cannot hold a relayed elicitation past the call's end."""
    asked: list[str] = []

    async def never(context: ClientRequestContext, params: types.ElicitRequestParams) -> types.ElicitResult:
        asked.append(params.message)
        await anyio.sleep(3600)
        raise AssertionError("unreachable")

    config = write_config(tmp_path, {"fake": table(fake={"tools": "ask,echo"})}, {"call_timeout": 2})
    async with connect(config, elicitation=never) as s:
        started = time.perf_counter()
        result = await s.call("call_tool", {"server": "fake", "tool": "ask", "arguments": {"question": "Q"}})
        assert result.is_error and "timed out" in texts(result)[0] and asked == ["Q"]
        assert time.perf_counter() - started < 10
        await wait_until(lambda: bool(s.logged("elicitation")))
        assert [e["action"] for e in s.logged("elicitation")] == ["cancel"]
        assert not any(o.relays for origins in s.gateway._origins.values() for o in origins)
        echo = await s.call("call_tool", {"server": "fake", "tool": "echo", "arguments": {"text": "alive"}})
        assert texts(echo)[0] == "alive"


def test_schema_tokens_count_unindexed_servers_and_upstream_instructions(
    tmp_path: Path, table: Any, catalog: Catalog
) -> None:
    """gateway_start.schema_tokens carries ``unindexed``; eager includes upstream instructions."""
    config = write_config(tmp_path, {"a": table("a"), "b": table("b"), "c": table("c")})
    cache_tools(catalog, config, "a", ["alpha"])
    before = _schema_tokens(config, catalog)
    assert before is not None and before["unindexed"] == 2 and set(before) == {"eager", "lazy", "unindexed", "describe", "output_schema"}
    entries = catalog.get("a").tools  # type: ignore[union-attr]
    catalog.update("a", config.servers["a"].fingerprint(), entries, instructions="Always ask first. " * 50)
    after = _schema_tokens(config, catalog)
    assert after is not None and after["eager"] >= before["eager"] + 200
