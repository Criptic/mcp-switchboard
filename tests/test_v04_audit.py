"""v0.4 (usage audit): lean describe_tools, config hot-reload, argument pre-validation, better
"did you mean", read cache + polling hint, observability (build id, peers, stop records)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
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

from mcp_switchboard import __version__, cli
from mcp_switchboard.bench import estimate_tokens
from mcp_switchboard.buildinfo import build_id, version_string
from mcp_switchboard.catalog import Catalog, ToolEntry
from mcp_switchboard.config import Config, ConfigError, load_config
from mcp_switchboard.events import RESULT_META_KEY, EventLog
from mcp_switchboard.gateway import Gateway, _StopRecorder
from mcp_switchboard.suggest import did_you_mean, suggest
from mcp_switchboard.upstream import UpstreamManager
from mcp_switchboard.validation import check_arguments, invalid_arguments_message, signature

from .conftest import FAKE_SERVER, FakeServerCmd

pytestmark = pytest.mark.anyio

JOB_TOOLS = ["echo", "get_job", "wait_for_job", "list_queue", "submit_job", "get_history", "add"]


def _fake_module() -> Any:
    spec = importlib.util.spec_from_file_location("fake_server_defs", FAKE_SERVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TOOL_DEFS: dict[str, dict[str, Any]] = _fake_module().TOOL_DEFS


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
    def build(name: str = "gpu", *, tools: list[str] | None = None, **extra: Any) -> dict[str, Any]:
        command, args = fake_server_cmd(name, marker_file=marker, tools=tools or JOB_TOOLS)
        return {"description": f"Fake {name}: jobs and queue", "command": command, "args": args, **extra}

    return build


def write_config(path: Path, servers: dict[str, Any], *, pin: list[str] | None = None, raw: str | None = None) -> None:
    """(Re)write the config; the mtime is pushed forward so a rewrite within one clock tick is seen."""
    before = path.stat().st_mtime_ns if path.exists() else 0
    if raw is None:
        data: dict[str, Any] = {}
        if pin is not None:
            data["pin"] = pin
        data["servers"] = servers
        raw = tomlkit.dumps(data)
    path.write_text(raw, encoding="utf-8")
    stamp = max(path.stat().st_mtime_ns, before + 1_000_000_000)
    os.utime(path, ns=(stamp, stamp))


def cache_real_tools(catalog: Catalog, config: Config, name: str, tools: list[str] | None = None) -> None:
    """Cache ``name`` with the fake server's real tool definitions (as if indexed earlier)."""
    entries = [
        ToolEntry(
            name,
            d["name"],
            d["description"],
            d["inputSchema"],
            output_schema=d.get("outputSchema"),
            annotations=d.get("annotations"),
        )
        for t in tools or JOB_TOOLS
        if (d := TOOL_DEFS[t])
    ]
    catalog.update(name, config.servers[name].fingerprint(), entries, at_start=True)


@dataclass
class Session:
    client: Client
    manager: UpstreamManager
    gateway: Gateway
    events: EventLog
    notifications: list[IncomingMessage] = field(default_factory=list)

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> types.CallToolResult:
        return await self.client.call_tool(name, arguments)

    async def run(self, server: str, tool: str, arguments: dict[str, Any] | None = None) -> types.CallToolResult:
        return await self.call("call_tool", {"server": server, "tool": tool, "arguments": arguments or {}})

    def logged(self, event: str) -> list[dict[str, Any]]:
        path = self.events.path
        if path is None or not path.exists():
            return []
        return [e for line in lines(path) if (e := json.loads(line))["event"] == event]

    def list_changes(self) -> int:
        return sum(isinstance(m, types.ToolListChangedNotification) for m in self.notifications)


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    return Catalog(tmp_path / "cache" / "catalog.json")


@pytest.fixture
def connect(tmp_path: Path, catalog: Catalog) -> Callable[..., Any]:
    @asynccontextmanager
    async def opener(config: Config, *, watch: bool = False) -> AsyncIterator[Session]:
        events = EventLog(tmp_path / "events")
        gateway: Gateway | None = None

        async def on_tools_changed(server: str) -> None:
            assert gateway is not None
            await gateway.upstream_tools_changed(server)

        async with UpstreamManager(
            config, catalog, log_dir=tmp_path / "logs", on_tools_changed=on_tools_changed, events=events
        ) as manager:
            gateway = Gateway(config, manager, catalog, events=events, watch_config=watch)
            session: Session | None = None

            async def on_message(message: IncomingMessage) -> None:
                assert session is not None
                session.notifications.append(message)

            async with Client(gateway.server, mode="legacy", message_handler=on_message) as client:
                session = Session(client, manager, gateway, events)
                yield session

    return opener


async def wait_until(predicate: Callable[[], bool], timeout: float = 15.0) -> None:
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.05)


# --------------------------------------------------------------------------- 1. describe_tools without outputSchema


async def test_describe_and_search_leave_output_schema_out_unless_asked(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog, marker: Path
) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"gpu": table()})
    config = load_config(path)
    cache_real_tools(catalog, config, "gpu")
    async with connect(config) as s:
        lean = json_of(await s.call("describe_tools", {"server": "gpu", "tools": ["add"]}))["tools"][0]
        assert "outputSchema" not in lean and lean["has_output_schema"] is True
        full = json_of(await s.call("describe_tools", {"server": "gpu", "tools": ["add"], "with_output_schema": True}))
        assert full["tools"][0]["outputSchema"]["required"] == ["result"]
        hits = json_of(await s.call("search_tools", {"query": "add two numbers", "with_schema": True}))["hits"]
        assert "input_schema" in hits[0] and "output_schema" not in hits[0]
        args = {"query": "add two numbers", "with_schema": True, "with_output_schema": True}
        hits = json_of(await s.call("search_tools", args))["hits"]
        assert hits[0]["output_schema"]["required"] == ["result"]
        assert lines(marker) == []  # all from the cache


def test_bench_reports_describe_cost_and_the_output_schema_share(tmp_path: Path, table: Any, catalog: Catalog) -> None:
    path = tmp_path / "config.toml"
    big = {"type": "object", "properties": {f"field_{i}": {"type": "string", "description": "x" * 80} for i in range(40)}}
    write_config(path, {"gpu": table()})
    config = load_config(path)
    entry = ToolEntry("gpu", "get_job", "Get a job.", {"type": "object"}, output_schema=big)
    catalog.update("gpu", config.servers["gpu"].fingerprint(), [entry])
    tokens = estimate_tokens(config, catalog)
    assert tokens["output_schema"] > 1000  # what describe_tools no longer returns by default
    assert tokens["describe"] < 50 < tokens["eager"]  # eager = native tools/list, outputSchema included
    assert tokens["describe_per_server"] == {"gpu": tokens["describe"]}


# --------------------------------------------------------------------------- 2. config hot-reload


async def test_config_reload_adds_changes_and_removes_servers(
    tmp_path: Path, table: Any, connect: Any, marker: Path
) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"gpu": table("gpu")})
    async with connect(load_config(path), watch=True) as s:
        unknown = await s.run("blender", "echo", {"text": "x"})
        assert unknown.is_error and "is not a known server" in texts(unknown)[0]

        write_config(path, {"gpu": table("gpu"), "blender": table("blender")})  # added while running
        added = await s.run("blender", "echo", {"text": "hello"})
        assert not added.is_error and texts(added)[0] == "hello"
        assert [r["name"] for r in json_of(await s.call("list_servers"))["servers"]] == ["gpu", "blender"]
        (reload,) = s.logged("config_reload")
        assert reload["ok"] is True and reload["added"] == ["blender"] and reload["removed"] == []

        changed = table("blender", description="changed")
        changed["args"] = [*changed["args"], "--instructions", "Be nice."]  # a new launch
        write_config(path, {"gpu": table("gpu"), "blender": changed})
        assert not (await s.run("blender", "echo", {"text": "again"})).is_error
        assert [line.split()[0] for line in lines(marker)] == ["blender", "blender"]  # restarted with the new spec

        write_config(path, {"gpu": table("gpu")})  # removed while running
        gone = await s.run("blender", "echo", {"text": "x"})
        assert gone.is_error and "is not a known server" in texts(gone)[0]
        reloads = s.logged("config_reload")
        assert reloads[1]["changed"] == ["blender"] and reloads[1]["stopped"] == ["blender"]
        assert reloads[2]["removed"] == ["blender"] and reloads[2]["stopped"] == ["blender"]
        assert [e["reason"] for e in s.logged("upstream_stop")] == ["config", "config"]
        assert s.manager.running() == []


async def test_invalid_config_keeps_the_running_one_and_is_reported(
    tmp_path: Path, table: Any, connect: Any
) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"gpu": table("gpu")})
    async with connect(load_config(path), watch=True) as s:
        write_config(path, {}, raw="[servers.gpu\nbroken = ")
        listing = json_of(await s.call("list_servers"))
        assert [r["name"] for r in listing["servers"]] == ["gpu"] and "invalid TOML" in listing["config_error"]
        assert not (await s.run("gpu", "echo", {"text": "still works"})).is_error
        missing = await s.run("nope", "echo", {})
        assert "config file has an error" in texts(missing)[0]
        (failed,) = s.logged("config_reload")
        assert failed["ok"] is False and "invalid TOML" in failed["error"]

        write_config(path, {"gpu": table("gpu"), "colab": table("colab")})
        listing = json_of(await s.call("list_servers"))
        assert "config_error" not in listing and [r["name"] for r in listing["servers"]] == ["gpu", "colab"]


async def test_reload_announces_tool_list_changes_only_when_the_listed_tools_change(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog
) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"gpu": table("gpu")})
    config = load_config(path)
    cache_real_tools(catalog, config, "gpu")
    async with connect(config, watch=True) as s:
        write_config(path, {"gpu": table("gpu", description="new words")})  # not a listed tool
        await s.call("list_servers")
        assert s.list_changes() == 0
        write_config(path, {"gpu": table("gpu", description="new words")}, pin=["gpu__get_job"])
        names = {t.name for t in (await s.client.list_tools(cache_mode="refresh")).tools}
        assert "gpu__get_job" in names
        await wait_until(lambda: s.list_changes() == 1)
        assert s.logged("config_reload")[-1]["tools_changed"] is True


# --------------------------------------------------------------------------- 3. argument pre-validation


def test_check_arguments_is_conservative() -> None:
    schema = TOOL_DEFS["get_history"]["inputSchema"]
    assert check_arguments(schema, {"model": "llama"}) == [
        "missing required 'model_or_family'",
        "unexpected 'model' (did you mean 'model_or_family'?)",
    ]
    assert check_arguments(schema, {"model_or_family": "llama", "days": "7"}) == []  # lax like pydantic
    assert check_arguments(schema, {"model_or_family": "llama", "extra": 1}) == []  # open schema
    assert check_arguments(schema, {"model_or_family": {"a": 1}}) == ["'model_or_family' must be string, got object"]
    submit = TOOL_DEFS["submit_job"]["inputSchema"]
    assert check_arguments(submit, {"name": "x", "command": "y"}) == [
        "missing required 'spec'",
        "unexpected 'name', 'command'",
    ]
    assert check_arguments(submit, {"spec": '{"name": "x", "command": "y"}'}) == []  # JSON-encoded object
    assert check_arguments(submit, {"spec": {}, "priority": "urgent"}) == [
        '\'priority\' must be one of "low"|"normal"|"high", got "urgent"'
    ]
    composed = {"type": "object", "properties": {"a": {"anyOf": [{"type": "string"}]}}, "allOf": [{}]}
    assert check_arguments({**composed, "additionalProperties": False}, {"a": 5, "b": 1}) == []
    assert check_arguments({"type": "object", "properties": {"a": {"type": "bogus"}}}, {"a": 1}) is None
    assert signature(submit).splitlines() == [
        "  spec: object {name, command} (required)",
        '  priority: "low"|"normal"|"high"',
        "  (no other keys allowed)",
    ]
    text = invalid_arguments_message("gpu", "get_history", ["missing required 'model_or_family'"], schema)
    assert text.startswith("invalid arguments for gpu.get_history: missing required 'model_or_family'. Expected:\n")


async def test_invalid_arguments_are_rejected_without_starting_the_upstream(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog, marker: Path
) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"gpu": table("gpu"), "loose": table("loose", validate_arguments=False)})
    config = load_config(path)
    cache_real_tools(catalog, config, "gpu")
    cache_real_tools(catalog, config, "loose")
    async with connect(config) as s:
        bad = await s.run("gpu", "get_history", {"model": "llama"})
        assert bad.is_error
        text = texts(bad)[0]
        assert text.startswith(
            "switchboard: invalid arguments for gpu.get_history: missing required 'model_or_family'; "
            "unexpected 'model' (did you mean 'model_or_family'?). Expected:\n  model_or_family: string (required)"
        )
        flat = await s.run("gpu", "submit_job", {"name": "train", "command": "python x.py"})
        assert flat.is_error and "missing required 'spec'" in texts(flat)[0]
        native = await s.call("gpu__submit_job", {"name": "train"})  # native routing is checked too
        assert native.is_error and "invalid arguments" in texts(native)[0]
        assert lines(marker) == []  # nothing was started for the bad calls

        calls = s.logged("call")
        assert [c["error_kind"] for c in calls] == ["invalid_arguments"] * 3
        assert calls[0]["server"] == "gpu" and calls[0]["tool"] == "get_history" and calls[0]["cold_start"] is False

        ok = await s.run("gpu", "get_history", {"model_or_family": "llama", "days": "7"})
        assert not ok.is_error and texts(ok)[0].startswith("get_history ok")
        opted_out = await s.run("loose", "get_history", {"model": "llama"})
        assert not opted_out.is_error  # validate_arguments = false: the upstream decides


async def test_dynamic_servers_validate_only_against_a_trustworthy_list(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog, marker: Path
) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"colab": table("colab", dynamic_tools=True)})
    config = load_config(path)
    cache_real_tools(catalog, config, "colab")  # every tool cached as a base tool
    async with connect(config) as s:
        bad = await s.run("colab", "get_history", {"model": "x"})
        assert bad.is_error and "invalid arguments" in texts(bad)[0]
        assert lines(marker) == []  # a base tool: its cached schema is trusted
    stale = [*JOB_TOOLS, "big"]
    cache_real_tools(catalog, config, "colab", ["echo"])
    entries = catalog.get("colab").tools + [  # type: ignore[union-attr]
        ToolEntry("colab", t, TOOL_DEFS[t]["description"], TOOL_DEFS[t]["inputSchema"]) for t in stale if t != "echo"
    ]
    catalog.update("colab", config.servers["colab"].fingerprint(), entries)  # runtime tools of an earlier run
    async with connect(config) as s:
        bad = await s.run("colab", "get_history", {"model": "x"})
        assert bad.is_error and "invalid arguments" in texts(bad)[0]
        assert len(lines(marker)) == 1  # checked only after a start confirmed the tool exists


# --------------------------------------------------------------------------- 4. did you mean


def test_suggestions_rank_by_shared_words_and_synonyms() -> None:
    gpu = ["get_capacity", "submit_job", "get_job", "wait_for_job", "cancel_job", "list_queue", "get_history"]
    assert "list_queue" in suggest("list_jobs", gpu)
    assert suggest("kill_job", gpu)[0] == "cancel_job"
    assert suggest("eco", ["echo", "add", "slow"]) == ["echo"]
    assert suggest("zzz", gpu) == []
    assert did_you_mean("gpus", ["blender", "gpu", "music"]) == " Did you mean gpu?"


async def test_unknown_tool_and_server_suggestions(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog
) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"gpu": table("gpu")})
    config = load_config(path)
    cache_real_tools(catalog, config, "gpu")
    async with connect(config) as s:
        await s.manager.ensure_started("gpu")  # running: an unknown name is re-listed once, then reported
        unknown = texts(await s.run("gpu", "list_jobs"))[0]
        assert "Unknown tool 'list_jobs'" in unknown and "list_queue" in unknown.split("Did you mean")[1]
        described = await s.call("describe_tools", {"server": "gpu", "tools": ["list_jobs"]})
        assert described.is_error and "list_queue" in texts(described)[0]
        server = await s.run("gpus", "get_job", {"job_id": "1"})
        assert "Did you mean gpu?" in texts(server)[0]


# --------------------------------------------------------------------------- 5. read cache + polling hint


async def test_read_only_results_are_cached_per_server(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog
) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"gpu": table("gpu", read_cache_seconds=30), "fresh": table("fresh")})
    config = load_config(path)
    async with connect(config) as s:
        first = await s.run("gpu", "get_job", {"job_id": "7"})
        second = await s.run("gpu", "get_job", {"job_id": "7"})
        assert texts(first)[0] == texts(second)[0] == "job 7 running (answer 1)"
        meta = (second.meta or {})[RESULT_META_KEY]
        assert meta["cached"] is True and meta["cache_age_s"] >= 0 and "cached" not in (first.meta or {})[RESULT_META_KEY]
        other = await s.run("gpu", "get_job", {"job_id": "8"})  # other arguments: not cached
        assert texts(other)[0] == "job 8 running (answer 2)"
        for _ in range(2):  # errors are never cached
            assert (await s.run("gpu", "get_job", {"job_id": "bad"})).is_error
        for _ in range(2):  # neither are tools without readOnlyHint
            await s.run("gpu", "submit_job", {"spec": {"name": "a", "command": "b"}})
        uncached = [await s.run("fresh", "get_job", {"job_id": "7"}) for _ in range(2)]  # cache off by default
        assert [texts(r)[0] for r in uncached] == ["job 7 running (answer 1)", "job 7 running (answer 2)"]

        flags = [(c["server"], c["tool"], c["cached"]) for c in s.logged("call")]
        assert flags.count(("gpu", "get_job", True)) == 1
        assert ("gpu", "submit_job", True) not in flags and ("fresh", "get_job", True) not in flags


async def test_read_cache_expires(tmp_path: Path, table: Any, connect: Any) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"gpu": table("gpu", read_cache_seconds=0.3)})
    async with connect(load_config(path)) as s:
        await s.run("gpu", "get_job", {"job_id": "1"})
        await anyio.sleep(0.5)
        assert texts(await s.run("gpu", "get_job", {"job_id": "1"}))[0].endswith("(answer 2)")


async def test_repeated_polling_gets_a_hint_about_the_wait_tool(
    tmp_path: Path, table: Any, connect: Any
) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"gpu": table("gpu"), "plain": table("plain", tools=["echo"])})
    async with connect(load_config(path)) as s:
        results = [await s.run("gpu", "get_job", {"job_id": "1"}) for _ in range(6)]
        hints = [[t for t in texts(r) if t.startswith("switchboard: tip:")] for r in results]
        assert hints[:4] == [[]] * 4 and hints[5] == []  # once per window
        (tip,) = hints[4]
        assert "gpu.get_job was called 5 times" in tip and "gpu.wait_for_job" in tip and "polling" in tip
        echoes = [await s.run("plain", "echo", {"text": "same"}) for _ in range(6)]
        assert all(len(texts(r)) == 1 for r in echoes)  # no wait* tool on that server: no tip


# --------------------------------------------------------------------------- 6. observability


def test_build_id_and_version_string(run_cli: Any) -> None:
    assert re.fullmatch(r"[0-9a-f]{12}", build_id())
    assert version_string() == f"{__version__} (build {build_id()})"
    code, out = run_cli("--version")
    assert code == 0 and out.strip() == f"mcp-switchboard {__version__} (build {build_id()})"


@pytest.fixture
def run_cli(capsys: pytest.CaptureFixture[str]) -> Callable[..., tuple[int, str]]:
    def invoke(*argv: str) -> tuple[int, str]:
        code = cli.main(list(argv))
        return code, capsys.readouterr().out

    return invoke


def _peer(root: Path, version: str, build: str) -> Path:
    day = root / "2026-12-20"
    day.mkdir(parents=True)
    start = {"v": 1, "ts": "2026-12-20T10:00:00.000Z", "event": "gateway_start", "version": version, "build": build}
    (day / "a.jsonl").write_text(json.dumps(start) + "\n" + json.dumps({"event": "call"}) + "\n", encoding="utf-8")
    return root


def test_doctor_compares_peer_builds(
    tmp_path: Path, tmp_home: Path, run_cli: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    same = _peer(tmp_path / "same", __version__, build_id())
    old = _peer(tmp_path / "old", "0.3.0", "aaaaaaaaaaaa")
    (tmp_home / "config.toml").write_text(
        tomlkit.dumps({"settings": {"peer_event_dirs": [str(old)]}}), encoding="utf-8"
    )
    monkeypatch.setenv("MCP_SWITCHBOARD_PEER_EVENTS", os.pathsep.join([str(same), str(tmp_path / "missing")]))
    out = run_cli("doctor")[1]
    assert f"ok   version {version_string()}" in out
    assert f"ok   peer {same}: same version and build" in out
    assert f"warn peer {old}: last gateway ran 0.3.0 (build aaaaaaaaaaaa)" in out
    assert f"warn peer {tmp_path / 'missing'}: no gateway_start found" in out


def test_peer_event_dirs_setting_is_validated(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[settings]\npeer_event_dirs = "x"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="peer_event_dirs"):
        load_config(path)


async def test_search_meta_events_carry_confidence_and_top(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog
) -> None:
    path = tmp_path / "config.toml"
    write_config(path, {"gpu": table("gpu")})
    config = load_config(path)
    cache_real_tools(catalog, config, "gpu")
    async with connect(config) as s:
        await s.call("search_tools", {"query": "job history of a model family"})
        await s.call("search_tools", {"query": "qqqzzz"})
        await s.call("list_servers")
        hit, miss, listing = s.logged("meta")
        assert hit["confidence"] in ("confident", "ambiguous") and hit["top"] == "gpu.get_history"
        assert miss["confidence"] == "no_match" and miss["top"] is None
        assert "confidence" not in listing


def test_gateway_stop_is_recorded_once(tmp_path: Path) -> None:
    events = EventLog(tmp_path / "events")
    stop = _StopRecorder(events, lambda: 3)
    stop.reason = "parent_exit"
    stop.record()
    stop.record("atexit")  # a later fallback finds it done
    events.close()
    assert events.path is not None
    (line,) = lines(events.path)
    record = json.loads(line)
    assert record["event"] == "gateway_stop" and record["reason"] == "parent_exit" and record["calls"] == 3
