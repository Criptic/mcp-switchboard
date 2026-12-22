"""Tests for usage statistics read from the gateway event log."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mcp_switchboard.usage import top_tools, usage_counts


def _call(server: str | None, tool: str | None, *, is_error: bool = False) -> str:
    event = {"v": 1, "event": "call", "server": server, "tool": tool, "is_error": is_error}
    return json.dumps(event) + "\n"


def _write(root: Path, day: str, name: str, lines: list[str]) -> Path:
    path = root / day / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")
    return path


def _day(days_ago: int) -> str:
    return (datetime.now(UTC).date() - timedelta(days=days_ago)).isoformat()


def test_counts_successful_calls_in_window(tmp_path: Path) -> None:
    root = tmp_path / "events"
    _write(root, _day(0), "gw1", [
        _call("music", "play"), _call("music", "play"), _call("music", "play", is_error=True),
        _call(None, None), json.dumps({"event": "meta", "tool": "search_tools"}) + "\n",
        '{"event": "call", "server": "music", "tool": "pla',  # partial line of a crashed process
    ])  # fmt: skip
    _write(root, _day(1), "gw2", [_call("blender", "render")])
    _write(root, _day(40), "gw3", [_call("blender", "render")] * 5)
    (root / "not-a-date").mkdir()
    assert usage_counts(events_dir=root) == {("music", "play"): 2, ("blender", "render"): 1}
    assert usage_counts(0, events_dir=root)[("blender", "render")] == 6
    assert usage_counts(1, events_dir=root) == {("music", "play"): 2}
    assert top_tools(5, 0, events_dir=root) == [("blender", "render", 6), ("music", "play", 2)]
    assert top_tools(1, events_dir=root) == [("music", "play", 2)]


def test_cache_follows_file_changes(tmp_path: Path) -> None:
    root = tmp_path / "events"
    path = _write(root, _day(0), "gw", [_call("a", "t")])
    assert usage_counts(events_dir=root) == {("a", "t"): 1}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_call("a", "t"))
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert usage_counts(events_dir=root) == {("a", "t"): 2}


def test_missing_dir_and_default_location(tmp_home: Path) -> None:
    assert usage_counts(events_dir=tmp_home / "nope") == {}
    _write(tmp_home / "logs" / "events", _day(0), "gw", [_call("x", "y")])
    assert usage_counts() == {("x", "y"): 1}
