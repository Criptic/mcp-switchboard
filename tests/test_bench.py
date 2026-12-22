"""Tests for the context-cost benchmark."""

from __future__ import annotations

import math
from pathlib import Path

import anyio
import pytest

from mcp_switchboard.bench import estimate_tokens, measure_live, pinned_tools
from mcp_switchboard.catalog import Catalog, ToolEntry
from mcp_switchboard.config import load_config, state_home
from mcp_switchboard.upstream import UpstreamManager

from .conftest import FakeServerCmd, MakeConfig


def _tool(server: str, name: str, words: int = 40) -> ToolEntry:
    schema = {"type": "object", "properties": {f"p{i}": {"type": "string", "description": "x" * 30} for i in range(5)}}
    return ToolEntry(server=server, name=name, description=" ".join(["word"] * words), input_schema=schema)


def _setup(tmp_path: Path, pins: str = "") -> tuple[object, Catalog]:
    path = tmp_path / "config.toml"
    path.write_text(
        f"{pins}\n[servers.big]\ndescription = \"Big server\"\ncommand = \"x\"\n"
        "[servers.small]\ncommand = \"y\"\n[servers.never]\ncommand = \"z\"\n"
        "[servers.off]\ncommand = \"o\"\nenabled = false\n",
        encoding="utf-8",
    )
    config = load_config(path)
    catalog = Catalog()
    catalog.update("big", config.servers["big"].fingerprint(), [_tool("big", f"t{i}") for i in range(30)])
    catalog.update("small", config.servers["small"].fingerprint(), [_tool("small", "only")])
    catalog.update("off", config.servers["off"].fingerprint(), [_tool("off", f"t{i}") for i in range(30)])
    return config, catalog


def test_estimate_tokens(tmp_path: Path) -> None:
    config, catalog = _setup(tmp_path)
    result = estimate_tokens(config, catalog)  # type: ignore[arg-type]
    assert set(result["per_server"]) == {"big", "small", "never"}  # disabled servers are not loaded
    assert result["per_server"]["never"] == 0 and result["unindexed"] == ["never"]
    assert result["eager"] == sum(result["per_server"].values())
    assert result["per_server"]["big"] > 25 * result["per_server"]["small"]
    assert 0 < result["lazy"] < result["eager"] and result["pinned"] == 0


def test_pins_add_to_lazy(tmp_path: Path) -> None:
    base = estimate_tokens(*_setup(tmp_path))  # type: ignore[arg-type]
    config, catalog = _setup(tmp_path, 'pin = ["small", "big__t3", "big__missing", "never"]')
    names = [t["name"] for t in pinned_tools(config, catalog)]  # type: ignore[arg-type]
    assert names == ["small__only", "big__t3"]
    result = estimate_tokens(config, catalog)  # type: ignore[arg-type]
    assert result["pinned"] > 0 and result["lazy"] >= base["lazy"] + result["pinned"] - 1
    assert math.isclose(result["eager"], base["eager"])


@pytest.mark.anyio
async def test_measure_live(tmp_path: Path, make_config: MakeConfig, fake_server_cmd: FakeServerCmd) -> None:
    command, args = fake_server_cmd("fake")
    config = make_config(
        tmp_path,
        {"fake": {"command": command, "args": args}, "broken": {"command": "definitely-not-a-command-xyz"}},
        {"startup_timeout": 30},
    )
    async with UpstreamManager(config, Catalog(), log_dir=state_home() / "logs") as manager:
        with anyio.fail_after(60):
            results = await measure_live(config, manager)
        assert manager.running() == []
    assert results["fake"]["cold_start_ms"] is not None and results["fake"]["list_ms"] is not None
    assert results["fake"]["tool_count"] and results["fake"]["error"] is None
    assert results["broken"]["error"] and results["broken"]["cold_start_ms"] is None
