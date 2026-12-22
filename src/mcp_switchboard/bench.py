"""Context-cost benchmark: schema tokens an agent loads eagerly vs. through the switchboard.

Token estimate = ceil(len(compact JSON) / 4) of what a client would load:
``eager`` = every enabled server's tools/list (as MCP Tool objects) plus its initialize
instructions (a client registering the servers directly loads both up front), ``lazy`` = the
gateway's own tools/list (meta-tools + pinned tools) plus its initialize instructions. Only the
cached catalog is used; servers never indexed count 0 and are listed under ``unindexed``.
``describe`` = what ``describe_tools(server, tools=[every tool])`` returns for every server (the
on-demand cost; since v0.4 without outputSchema), ``output_schema`` = the outputSchema share
that describe_tools now leaves out unless ``with_output_schema=true``. Pinned tools keep their
outputSchema (clients validate structuredContent against it).
``measure_live`` additionally starts each server once (cold start and list latency).
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from .catalog import Catalog, ToolEntry
from .config import Config

if TYPE_CHECKING:
    from .upstream import UpstreamManager


def _tokens(payload: object) -> int:
    if not payload:
        return 0
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return math.ceil(len(text) / 4)


def _tool_json(entry: ToolEntry, name: str | None = None, description: str | None = None) -> dict[str, Any]:
    """An MCP ``Tool`` as it appears on the wire."""
    tool: dict[str, Any] = {"name": name or entry.name}
    if entry.title:
        tool["title"] = entry.title
    tool["description"] = entry.description if description is None else description
    tool["inputSchema"] = entry.input_schema or {"type": "object"}
    if entry.output_schema:
        tool["outputSchema"] = entry.output_schema
    if entry.annotations:
        tool["annotations"] = entry.annotations
    return tool


def _allowed(config: Config, catalog: Catalog, server: str) -> list[ToolEntry]:
    spec = config.servers[server]
    cached = catalog.get(server)
    if cached is None or not catalog.is_fresh(spec):
        return []
    return [t for t in cached.tools if spec.tool_allowed(t.name)]


def pinned_tools(config: Config, catalog: Catalog, *, taken: Sequence[str] = ()) -> list[dict[str, Any]]:
    """Pinned tools as the gateway lists them natively (``<server>__<tool>``, from the cache only)."""
    enabled = {s.name for s in config.enabled_servers()}
    tools: dict[str, dict[str, Any]] = {}
    for server, tool in config.pinned():
        if server not in enabled:
            continue
        for entry in _allowed(config, catalog, server):
            name = f"{server}__{entry.name}"
            if (tool is None or entry.name == tool) and name not in tools and name not in taken:
                tools[name] = _tool_json(entry, name, f"[{server}] {entry.description}".rstrip())
    return list(tools.values())


class _NoManager:
    """Stands in for the UpstreamManager: building the gateway's tool list never starts anything."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(f"bench: the upstream manager is not available ({name})")


def _gateway_surface(config: Config, catalog: Catalog) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """(meta-tools, natively listed tools, initialize instructions) of a fresh gateway for ``config``.

    Built from the gateway itself so the estimate follows its real tool list; at startup the
    native tools are the pinned ones (nothing is activated yet).
    """
    from . import gateway  # lazily: imports the MCP server stack

    gw = gateway.Gateway(config, _NoManager(), catalog)  # type: ignore[arg-type]

    def wire(tool: Any) -> dict[str, Any]:
        return tool.model_dump(mode="json", by_alias=True, exclude_none=True)

    meta = [wire(t) for t in gw._meta_tools]
    native = [wire(gateway._native_tool(name, entry)) for name, entry in gw._native_tools().items()]
    return meta, native, gw.server.instructions or ""


def estimate_tokens(config: Config, catalog: Catalog) -> dict[str, Any]:
    """``{"eager", "lazy", "pinned", "per_server": {name: int}, "unindexed": [names], "describe",
    "describe_per_server": {name: int}, "output_schema"}`` (see module doc)."""
    from .gateway import _tool_detail  # lazily: imports the MCP server stack

    per_server: dict[str, int] = {}
    describe: dict[str, int] = {}
    output_schema = 0
    unindexed: list[str] = []
    for spec in config.enabled_servers():
        if not catalog.is_fresh(spec):
            unindexed.append(spec.name)
        cached = catalog.get(spec.name)
        instructions = cached.instructions if cached is not None and catalog.is_fresh(spec) else None
        allowed = _allowed(config, catalog, spec.name)
        tools = _tokens([_tool_json(t) for t in allowed])
        per_server[spec.name] = tools + _tokens(instructions or "")
        describe[spec.name] = _tokens([_tool_detail(t) for t in allowed])
        output_schema += _tokens([_tool_detail(t, with_output_schema=True) for t in allowed]) - describe[spec.name]
    meta, pinned, instructions = _gateway_surface(config, catalog)
    return {
        "eager": sum(per_server.values()),
        "lazy": _tokens([*meta, *pinned]) + _tokens(instructions),
        "pinned": _tokens(pinned),
        "per_server": per_server,
        "unindexed": unindexed,
        "describe": sum(describe.values()),
        "describe_per_server": describe,
        "output_schema": max(output_schema, 0),
    }


@dataclass
class LiveResult:
    server: str
    cold_start_ms: int | None = None  # spawn + initialize + first tools/list
    list_ms: int | None = None  # a tools/list on the warm server
    tool_count: int | None = None
    error: str | None = None


async def measure_live(config: Config, manager: UpstreamManager) -> dict[str, dict[str, Any]]:
    """Start every enabled server once (stopping it again): cold start and list latency."""
    from .upstream import UpstreamError, track_launches

    results: dict[str, dict[str, Any]] = {}
    for spec in config.enabled_servers():
        row = LiveResult(spec.name)
        try:
            await manager.stop(spec.name)
            started = time.perf_counter()
            with track_launches():
                await manager.ensure_started(spec.name, reason="index")
            row.cold_start_ms = round((time.perf_counter() - started) * 1000)
            started = time.perf_counter()
            tools = await manager.list_tools(spec.name, refresh=True, reason="index")
            row.list_ms = round((time.perf_counter() - started) * 1000)
            row.tool_count = len(tools)
        except UpstreamError as exc:
            row.error = str(exc).splitlines()[0][:200]
        finally:
            await manager.stop(spec.name)
        results[spec.name] = asdict(row)
    return results
