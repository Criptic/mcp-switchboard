"""Usage statistics from the gateway event log: successful calls per (server, tool).

Feeds usage-learned search ranking and ``mcp-switchboard pin top``. The event log lives in
``state_home()/logs/events/<YYYY-MM-DD>/<gw>.jsonl`` (DESIGN.md, v0.2 A); only ``call`` events
without ``is_error`` count. The window is applied per UTC date directory (day granularity).
Parsed files are cached in-process by (mtime, size), so calling this per search is cheap.
"""

from __future__ import annotations

import json
import re
import threading
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .config import state_home

_DATE_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_lock = threading.Lock()
_files: dict[Path, tuple[int, int, Counter[tuple[str, str]]]] = {}  # path -> (mtime_ns, size, counts)


def default_events_dir() -> Path:
    return state_home() / "logs" / "events"


def _file_counts(path: Path, mtime_ns: int, size: int) -> Counter[tuple[str, str]]:
    cached = _files.get(path)
    if cached is not None and cached[:2] == (mtime_ns, size):
        return cached[2]
    counts: Counter[tuple[str, str]] = Counter()
    try:
        with path.open("rb") as fh:
            for raw in fh:
                if b'"call"' not in raw:
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue  # a partial last line of a crashed process
                if not isinstance(event, dict) or event.get("event") != "call" or event.get("is_error"):
                    continue
                server, tool = event.get("server"), event.get("tool")
                if isinstance(server, str) and isinstance(tool, str) and server and tool:
                    counts[(server, tool)] += 1
    except OSError:
        return Counter()
    _files[path] = (mtime_ns, size, counts)
    return counts


def usage_counts(window_days: int = 30, *, events_dir: Path | None = None) -> dict[tuple[str, str], int]:
    """Successful ``call`` events per (server, tool) in the last ``window_days`` UTC days (0 = all)."""
    root = events_dir if events_dir is not None else default_events_dir()
    oldest: date | None = None
    if window_days > 0:
        oldest = datetime.now(UTC).date() - timedelta(days=window_days - 1)
    total: Counter[tuple[str, str]] = Counter()
    try:
        days = [d for d in root.iterdir() if d.is_dir() and _DATE_DIR.match(d.name)]
    except OSError:
        return {}
    with _lock:
        for day in days:
            if oldest is not None and date.fromisoformat(day.name) < oldest:
                continue
            try:
                files = list(day.glob("*.jsonl"))
            except OSError:
                continue
            for path in files:
                try:
                    stat = path.stat()
                except OSError:
                    continue
                total.update(_file_counts(path, stat.st_mtime_ns, stat.st_size))
    return dict(total)


def top_tools(
    n: int, window_days: int = 30, *, events_dir: Path | None = None
) -> list[tuple[str, str, int]]:
    """The ``n`` most-called (server, tool, count), most calls first (ties by name)."""
    counts = usage_counts(window_days, events_dir=events_dir)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [(server, tool, count) for (server, tool), count in ranked[: max(n, 0)]]
