"""``mcp-switchboard`` command line (argparse; exit codes 0 ok, 1 runtime error, 2 usage/config)."""

from __future__ import annotations

import argparse
import difflib
import functools
import io
import json
import math
import os
import re
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio

from mcp_switchboard import __version__, clients
from mcp_switchboard.buildinfo import build_id, version_string
from mcp_switchboard.catalog import Catalog, ToolEntry, search_confidence
from mcp_switchboard.config import (
    Config,
    ConfigError,
    ServerSpec,
    default_config_path,
    load_config,
    remove_server,
    save_pins,
    save_server,
    split_pin,
    state_home,
)
from mcp_switchboard.events import (
    CLI_CLIENT,
    CallTrace,
    EventLog,
    EventReader,
    events_dir,
    format_event,
    with_call_meta,
)

if TYPE_CHECKING:
    import mcp_types as types

    from mcp_switchboard.upstream import Launch, UpstreamManager

EXIT_OK, EXIT_RUNTIME, EXIT_USAGE = 0, 1, 2
FOLLOW_INTERVAL = 0.5
DEFAULT_EVENT_LINES = 50
_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$")
_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

STARTER_CONFIG = """\
# mcp-switchboard configuration.
# Agents see only a short directory of these servers plus a few meta-tools; a server is
# started when one of its tools is actually used and stopped again after idle_timeout.

[settings]
idle_timeout = 600        # seconds an upstream may sit idle before it is stopped (0 = never)
startup_timeout = 60      # seconds for spawn + initialize + list_tools
call_timeout = 300        # seconds per proxied tool call
expose = "discovery"      # "discovery" (meta-tools only) | "activate" (also activate_server)
max_running = 8           # stop least-recently-used idle upstreams beyond this many
events = true             # event log for monitoring (logs/events/; see `mcp-switchboard events`)
event_retention_days = 30 # delete older event logs on gateway start (0 = keep forever)
forward_instructions = true  # show a server's usage notes with its first call result
result_budget_bytes = 32768  # larger call results are spooled; fetch pages with get_result (0 = never)
breaker_failures = 3      # failed starts in a row before a server fails fast for breaker_cooldown s
usage_boost = 0.5         # rank often-used tools higher in search (0 = off)

# pin = ["github__create_pull_request"]   # list these tools natively ("server" = all its tools);
#                                         # must precede the first [table]; see `mcp-switchboard pin`

# Add servers with `mcp-switchboard add ...`, `mcp-switchboard import --from claude`, or by hand.
# The description is what agents route on: say what the server is for, in plain words.
#
# [servers.github]
# description = "GitHub: repositories, issues, pull requests, code search"
# tags = ["git", "pr", "issues"]
# command = "npx"
# args = ["-y", "@modelcontextprotocol/server-github"]
# env = { GITHUB_PERSONAL_ACCESS_TOKEN = "${GITHUB_TOKEN}" }
#
# [servers.linear]
# description = "Linear issue tracker"
# url = "https://mcp.linear.app/mcp"
# headers = { Authorization = "Bearer ${LINEAR_API_KEY}" }
#
# [profiles.codex]          # `serve --profile codex` exposes only these servers
# servers = ["github"]
#
# [aliases]                 # search vocabulary: word -> expansion
# k8s = "kubernetes"
"""


class UsageError(Exception):
    """Bad command-line input (exit code 2)."""


# --------------------------------------------------------------------------- helpers


def _config_path(args: argparse.Namespace) -> Path:
    return args.config if args.config is not None else default_config_path()


def _load(args: argparse.Namespace) -> Config:
    return load_config(_config_path(args))


def _spec(config: Config, name: str) -> ServerSpec:
    if name not in config.servers:
        close = difflib.get_close_matches(name, list(config.servers), n=3)
        hint = f" (did you mean: {', '.join(close)}?)" if close else ""
        raise UsageError(f"unknown server {name!r}{hint}; see `mcp-switchboard list`")
    return config.servers[name]


def _pairs(values: list[str] | None, flag: str) -> dict[str, str]:
    """Parse repeated ``K=V`` options."""
    result = {}
    for item in values or ():
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise UsageError(f"{flag} expects KEY=VALUE, got {item!r}")
        result[key] = value
    return result


def _manager(config: Config, catalog: Catalog, events: EventLog | None = None) -> UpstreamManager:
    from mcp_switchboard.upstream import UpstreamManager

    return UpstreamManager(config, catalog, log_dir=state_home() / "logs", events=events)


def _cli_events(config: Config) -> EventLog:
    """Event log for one-shot commands that start servers (they log like a gateway would)."""
    return EventLog(events_dir(), client=CLI_CLIENT) if config.settings.events else EventLog.disabled()


def _record_call(
    events: EventLog,
    trace: CallTrace,
    launches: list[Launch],
    result: types.CallToolResult | None,
    error: Exception | None = None,
) -> int:
    """Log a finished CLI call; returns its duration in ms."""
    duration_ms = trace.duration_ms()
    launch = launches[0] if launches else None
    events.record_call(
        trace,
        duration_ms=duration_ms,
        cold_start=launch is not None,
        startup_ms=launch.startup_ms if launch else None,
        result=result,
        error_kind=getattr(error, "kind", "upstream_error") if error is not None else None,
        error=str(error) if error is not None else None,
    )
    return duration_ms


def _parse_since(text: str) -> datetime:
    """``1h`` / ``30m`` / ``2d`` (ago) or an ISO date/time (naive = local time)."""
    if match := _DURATION_RE.match(text.strip().lower()):
        return datetime.now(UTC) - timedelta(seconds=float(match[1]) * _DURATION_UNITS[match[2]])
    try:
        parsed = datetime.fromisoformat(text.strip())
    except ValueError:
        raise UsageError(f"--since expects a duration like 30m, 1h, 2d or an ISO date/time, got {text!r}") from None
    return parsed if parsed.tzinfo else parsed.astimezone()


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def _catalog_state(catalog: Catalog, spec: ServerSpec) -> tuple[str, int | None, str | None]:
    """(state, tool count, last start error) where state is indexed | stale | failed | not indexed.

    An indexed server keeps its tools after a failed start; the error is still reported.
    """
    cat = catalog.get(spec.name)
    if cat is None:
        return "not indexed", None, None
    if catalog.is_fresh(spec):
        return "indexed", len(cat.tools), cat.error
    if cat.error is not None and cat.fingerprint == spec.fingerprint():
        return "failed", None, cat.error
    return "stale", None, None


def _tool_detail(tool: ToolEntry) -> dict[str, Any]:
    detail: dict[str, Any] = {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.input_schema,
    }
    if tool.title:
        detail["title"] = tool.title
    if tool.output_schema:
        detail["outputSchema"] = tool.output_schema
    if tool.annotations:
        detail["annotations"] = tool.annotations
    return detail


# --------------------------------------------------------------------------- commands


def cmd_serve(args: argparse.Namespace) -> int:
    from mcp_switchboard import gateway

    anyio.run(functools.partial(gateway.serve_stdio, _load(args), profile=args.profile))
    return EXIT_OK


def cmd_list(args: argparse.Namespace) -> int:
    config, catalog = _load(args), Catalog()
    rows = []
    for spec in config.servers.values():
        state, count, error = _catalog_state(catalog, spec)
        rows.append(
            {
                "name": spec.name,
                "enabled": spec.enabled,
                "transport": spec.transport,
                "description": spec.description,
                "tags": list(spec.tags),
                "catalog": state,
                "tool_count": count,
                "error": error,
            }
        )
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return EXIT_OK
    if not rows:
        print(f"No servers configured in {_config_path(args)}. Try `mcp-switchboard import --from claude`.")
        return EXIT_OK
    width = max(len(r["name"]) for r in rows)
    for r in rows:
        state = f"{r['tool_count']} tools" if r["catalog"] == "indexed" else r["catalog"]
        if not r["enabled"]:
            state = "disabled"
        description = r["description"] or "(no description)"
        print(f"{r['name']:<{width}}  {state:<12} {description[:90]}")
        if r["error"]:
            print(f"{'':<{width}}  last error: {r['error'].splitlines()[0][:120]}")
    return EXIT_OK


def cmd_index(args: argparse.Namespace) -> int:
    config, catalog = _load(args), Catalog()
    specs = [_spec(config, n) for n in args.servers] if args.servers else config.enabled_servers()
    if not specs:
        _err("nothing to index: no enabled servers configured")
        return EXIT_RUNTIME

    async def run() -> int:
        from mcp_switchboard.upstream import UpstreamError

        failures = 0
        async with _manager(config, catalog, events) as manager:
            for spec in specs:
                cached = not args.force and catalog.is_fresh(spec)
                try:
                    tools = await manager.list_tools(spec.name, refresh=args.force, reason="index")
                except UpstreamError as exc:
                    failures += 1
                    _err(f"{spec.name}: FAILED - {exc}")
                    continue
                finally:
                    await manager.stop(spec.name)
                print(f"{spec.name}: {len(tools)} tools{' (cached)' if cached else ''}")
        return EXIT_RUNTIME if failures else EXIT_OK

    events = _cli_events(config)
    try:
        return anyio.run(run)
    finally:
        events.close()


def cmd_search(args: argparse.Namespace) -> int:
    from mcp_switchboard.usage import usage_counts

    config = _load(args)
    specs = [_spec(config, args.server)] if args.server else config.enabled_servers()
    settings = config.settings
    usage = usage_counts(settings.usage_window_days) if settings.usage_boost > 0 else None
    hits = Catalog().search(
        " ".join(args.query),
        specs,
        limit=args.limit,
        usage=usage,
        aliases=config.aliases,
        usage_boost=settings.usage_boost,
    )
    if not hits:
        print("No matches.")
    elif args.explain:
        print(f"confidence: {search_confidence(hits)}")
    for hit in hits:
        if hit.tool is None:
            print(f"{hit.server} (not indexed; run `mcp-switchboard index {hit.server}`)  {hit.summary}")
        else:
            print(f"{hit.server}.{hit.tool}  {hit.summary}")
        if args.explain:
            parts = ", ".join(f"{k}={v:g}" for k, v in hit.score_parts.items())
            print(f"    score {hit.score:g} = {parts}")
            print(f"    why: {', '.join(hit.why) or '-'}")
    return EXIT_OK


def _pin_label(config: Config, catalog: Catalog, pin: str) -> str:
    """How a pin resolves against the cached catalog (doctor and `pin list`)."""
    hit = split_pin(pin, config.servers)
    if hit is None:
        return "unknown server"
    server, tool = hit
    spec = config.servers[server]
    if not spec.enabled:
        return "server disabled"
    cached = catalog.get(server)
    if cached is None or not catalog.is_fresh(spec):
        return f"not indexed (run `mcp-switchboard index {server}`)"
    allowed = [t.name for t in cached.tools if spec.tool_allowed(t.name)]
    if tool is None:
        return f"{len(allowed)} tools"
    if tool not in allowed:
        close = difflib.get_close_matches(tool, allowed, n=1)
        return f"tool not in catalog{f' (did you mean {server}__{close[0]}?)' if close else ''}"
    return "ok"


def _since_days(text: str) -> int:
    """``--since`` as a whole number of days back (at least 1)."""
    seconds = (datetime.now(UTC) - _parse_since(text)).total_seconds()
    return max(1, math.ceil(seconds / 86400))


def cmd_pin(args: argparse.Namespace) -> int:
    path = _config_path(args)
    config = load_config(path)
    catalog = Catalog()
    pins = list(config.pins)
    if args.pin_cmd == "list":
        if not pins:
            print(f"No pinned tools in {path}. Add some with `mcp-switchboard pin add SERVER__TOOL`.")
        width = max((len(p) for p in pins), default=0)
        for pin in pins:
            print(f"{pin:<{width}}  {_pin_label(config, catalog, pin)}")
        for profile, profile_pins in config.profile_pins.items():
            print(f"profile {profile}: {', '.join(profile_pins) or '(none)'}")
        return EXIT_OK
    if args.pin_cmd == "add":
        new = list(args.specs)
    elif args.pin_cmd == "remove":
        missing = [p for p in args.specs if p not in pins]
        if missing:
            raise UsageError(f"not pinned: {', '.join(missing)}; see `mcp-switchboard pin list`")
        save_pins(path, [p for p in pins if p not in args.specs])
        print(f"Unpinned {', '.join(args.specs)} in {path}")
        return EXIT_OK
    else:  # top
        from mcp_switchboard.usage import top_tools

        if args.n < 1:
            raise UsageError("pin top expects N >= 1")
        days = _since_days(args.since) if args.since else config.settings.usage_window_days
        ranked = [(s, t, c) for s, t, c in top_tools(10**6, days) if s in config.servers]
        new = [f"{s}__{t}" for s, t, _ in ranked[: args.n]]
        if not new:
            _err(f"no successful calls in the event log{' since ' + args.since if args.since else ''}")
            return EXIT_RUNTIME
        for s, t, c in ranked[: args.n]:
            print(f"{s}__{t}  {c} calls")
        if args.replace:
            pins = []
    for spec in new:
        if split_pin(spec, config.servers) is None:
            server = spec.partition("__")[0]
            close = difflib.get_close_matches(server, list(config.servers), n=1)
            hint = f" (did you mean {close[0]!r}?)" if close else ""
            raise UsageError(f"{spec!r} does not name a configured server{hint}; use SERVER or SERVER__TOOL")
    added = [p for p in dict.fromkeys(new) if p not in pins]
    save_pins(path, [*pins, *added])
    replaced = " (replaced)" if args.pin_cmd == "top" and args.replace else ""
    print(f"Pinned {', '.join(added) or 'nothing new'} in {path}{replaced}")
    for spec in added:
        label = _pin_label(config, catalog, spec)
        if label != "ok" and not label.endswith(" tools"):
            _err(f"note: {spec}: {label}; pinned tools are listed only from the cached catalog")
    return EXIT_OK


def cmd_bench(args: argparse.Namespace) -> int:
    from mcp_switchboard.bench import estimate_tokens, measure_live

    config, catalog = _load(args), Catalog()
    live: dict[str, dict[str, Any]] = {}
    if args.live:

        async def run() -> dict[str, dict[str, Any]]:
            async with _manager(config, catalog, events) as manager:
                return await measure_live(config, manager)

        events = _cli_events(config)
        try:
            live = anyio.run(run)
        finally:
            events.close()
    result = estimate_tokens(config, catalog)
    if args.json:
        print(json.dumps({**result, "live": live} if args.live else result, indent=2))
        return EXIT_OK
    rows = [(name, tokens) for name, tokens in result["per_server"].items()]
    width = max([len(n) for n, _ in rows] + [8])
    header = f"{'server':<{width}}  {'tokens':>7}  {'describe':>8}"
    if args.live:
        header += f"  {'cold start':>10}  {'list':>7}"
    print(header)
    for name, tokens in rows:
        unindexed = name in result["unindexed"]
        described = result["describe_per_server"].get(name, 0)
        line = f"{name:<{width}}  {tokens if not unindexed else 'n/a':>7}  {described if not unindexed else 'n/a':>8}"
        if args.live:
            row = live.get(name, {})
            if row.get("error"):
                line += f"  FAILED: {row['error'][:80]}"
            else:
                line += f"  {_ms(row.get('cold_start_ms')):>10}  {_ms(row.get('list_ms')):>7}"
        print(line)
    eager, lazy = result["eager"], result["lazy"]
    saved = ""
    if eager:
        change = 100 * (eager - lazy) / eager
        saved = f" ({change:.0f}% less)" if change >= 0 else f" ({-change:.0f}% more)"
    print(f"{'eager':<{width}}  {eager:>7}   every server's tools/list loaded up front")
    print(f"{'lazy':<{width}}  {lazy:>7}   switchboard meta-tools + instructions + pins ({result['pinned']}){saved}")
    print(
        f"{'describe':<{width}}  {result['describe']:>7}   describe_tools of every tool, on demand "
        f"(outputSchemas left out: {result['output_schema']}; with_output_schema=true adds them)"
    )
    if result["unindexed"]:
        print(f"not indexed (counted as 0): {', '.join(result['unindexed'])}; run `mcp-switchboard index`")
    return EXIT_OK


def _ms(value: int | None) -> str:
    return "-" if value is None else f"{value} ms"


def cmd_tools(args: argparse.Namespace) -> int:
    config, catalog = _load(args), Catalog()
    spec = _spec(config, args.server)

    async def fetch() -> list[ToolEntry]:
        async with _manager(config, catalog) as manager:
            return await manager.list_tools(spec.name)

    tools = anyio.run(fetch)
    if not args.tools:
        width = max((len(t.name) for t in tools), default=0)
        for tool in tools:
            print(f"{tool.name:<{width}}  {tool.summary()}")
        return EXIT_OK
    by_name = {t.name: t for t in tools}
    unknown = [n for n in args.tools if n not in by_name]
    for name in unknown:
        close = difflib.get_close_matches(name, list(by_name), n=3)
        _err(
            f"unknown tool {name!r} on {spec.name}"
            + (f" (did you mean: {', '.join(close)}?)" if close else "")
        )
    found = [_tool_detail(by_name[n]) for n in args.tools if n in by_name]
    if found:
        print(json.dumps(found, indent=2, ensure_ascii=False))
    return EXIT_RUNTIME if unknown else EXIT_OK


def cmd_call(args: argparse.Namespace) -> int:
    config, catalog = _load(args), Catalog()
    spec = _spec(config, args.server)
    try:
        arguments = json.loads(args.args)
    except json.JSONDecodeError as exc:
        raise UsageError(f"--args is not valid JSON: {exc}") from None
    if not isinstance(arguments, dict):
        raise UsageError("--args must be a JSON object")
    events = _cli_events(config)

    async def call() -> types.CallToolResult:
        from mcp_switchboard.upstream import UpstreamError, track_launches

        trace = CallTrace(spec.name, args.tool, "call_tool", arguments)
        async with _manager(config, catalog, events) as manager:
            with track_launches() as launches:
                try:
                    result = await manager.call_tool(spec.name, args.tool, arguments)
                except UpstreamError as exc:
                    _record_call(events, trace, launches, None, exc)
                    raise
            duration_ms = _record_call(events, trace, launches, result)
            return with_call_meta(result, trace.result_meta(duration_ms=duration_ms, cold_start=bool(launches)))

    try:
        result = anyio.run(call)
    finally:
        events.close()
    print(
        json.dumps(
            result.model_dump(mode="json", by_alias=True, exclude_none=True), indent=2, ensure_ascii=False
        )
    )
    return EXIT_RUNTIME if result.is_error else EXIT_OK


def cmd_events(args: argparse.Namespace) -> int:
    since = _parse_since(args.since) if args.since else None
    reader = EventReader(events_dir(), since=since, server=args.server)

    def show(batch: list[dict[str, Any]]) -> None:
        for event in batch:
            print(json.dumps(event, ensure_ascii=False) if args.json else format_event(event), flush=True)

    first = reader.poll()
    if since is None and args.lines >= 0:
        first = first[-args.lines :] if args.lines else []
    if not first and not args.follow and not args.json:
        _err(f"no events{' matching' if since or args.server else ''} in {events_dir()}")
    show(first)
    if not args.follow:
        return EXIT_OK
    try:
        while True:
            time.sleep(FOLLOW_INTERVAL)
            show(reader.poll())
    except KeyboardInterrupt:
        return EXIT_OK


def cmd_add(args: argparse.Namespace) -> int:
    if args.command is None and args.arg:
        raise UsageError("--arg requires --command")
    if args.command is not None and args.header:
        raise UsageError("--header requires --url")
    spec = ServerSpec(
        name=args.name,
        description=args.description,
        tags=tuple(args.tag or ()),
        transport=args.transport or ("stdio" if args.command is not None else "http"),
        command=args.command,
        args=tuple(args.arg or ()),
        env=_pairs(args.env, "--env"),
        cwd=args.cwd,
        url=args.url,
        headers=_pairs(args.header, "--header"),
    )
    path = _config_path(args)
    save_server(path, spec, replace=args.replace)
    print(f"{'Saved' if args.replace else 'Added'} server {spec.name!r} in {path}")
    if not spec.description:
        _err("warning: no --description given; agents route on descriptions, so add one")
    return EXIT_OK


def cmd_remove(args: argparse.Namespace) -> int:
    path = _config_path(args)
    if not remove_server(path, args.name):
        _err(f"no server named {args.name!r} in {path}")
        return EXIT_RUNTIME
    catalog = Catalog()
    if catalog.get(args.name) is not None:
        catalog.drop(args.name)
    print(f"Removed server {args.name!r} from {path}")
    return EXIT_OK


def cmd_import(args: argparse.Namespace) -> int:
    config_path = _config_path(args)
    result = clients.import_servers(
        args.client,
        config_path,
        names=args.only,
        remove_from_client=args.remove,
        scope=args.scope,
        project_dir=args.project_dir,
        dry_run=args.dry_run,
    )
    would = "Would " if result.dry_run else ""
    names = [s.name for s in result.imported]
    print(
        f"{would}{'import' if would else 'Imported'} {len(names)} server(s) from {result.source} "
        f"into {config_path}" + (f": {', '.join(names)}" if names else "")
    )
    for name, reason in result.skipped.items():
        print(f"  skipped {name}: {reason}")
    if result.removed:
        print(f"{would}{'remove' if would else 'Removed'} from {args.client}: {', '.join(result.removed)}")
    if result.backup:
        print(f"Backup of {result.source}: {result.backup}")
    if names and not args.remove:
        print(
            f"{args.client} still loads these directly; re-run with --remove once the gateway is installed."
        )
    undescribed = [s.name for s in result.imported if not s.description]
    if undescribed:
        _err(
            f"note: agents route on descriptions; add a `description` in {config_path} for: "
            + ", ".join(undescribed)
        )
    try:
        if args.client == "claude" and args.scope == "user":
            for project, local in clients.claude_local_servers().items():
                _err(f"note: {_local_scope_note(project, local)}")
        if result.imported and not result.dry_run:
            for name, missing in clients.codex_unforwarded_vars(load_config(config_path)).items():
                _err(f"note: {_codex_env_note(name, missing)}")
    except clients.ClientError:
        pass  # the notes are advisory; doctor reports unreadable client files
    return EXIT_OK


def _local_scope_note(project: str, names: list[str]) -> str:
    return (
        f"Claude Code still loads these local-scope servers in {project}: {', '.join(names)}. They are not "
        f"imported automatically: add each with `mcp-switchboard add`, then run `claude mcp remove -s local "
        f"<name>` in that project."
    )


def _codex_env_note(name: str, missing: list[str]) -> str:
    return (
        f"codex passes only listed environment variables to MCP servers, and its {name!r} entry does not "
        f"forward {', '.join(missing)}; re-run `mcp-switchboard install codex` to add them to env_vars."
    )


def _for_clients(args: argparse.Namespace, action: Callable[[str], clients.InstallResult]) -> int:
    """Run install/uninstall for one client or (``all``) every detected one."""
    if args.client == "all":
        targets = clients.detected_clients(scope=args.scope, project_dir=args.project_dir)
        if not targets:
            _err(f"no supported clients detected for --scope {args.scope}")
            return EXIT_RUNTIME
    else:
        targets = [args.client]
    failures = 0
    for client in targets:
        try:
            result = action(client)
        except clients.ClientError as exc:
            if args.client != "all":
                raise
            failures += 1
            _err(f"{client}: {exc}")
            continue
        _print_install(result, args.name)
    return EXIT_RUNTIME if failures else EXIT_OK


def _print_install(result: clients.InstallResult, name: str) -> None:
    if result.action == "instructions":
        print(result.message)
        return
    verb = {"added": "add", "updated": "update", "removed": "remove"}.get(result.action)
    if result.dry_run and verb:
        print(f"{result.client}: would {verb} {name!r} in {result.path}")
        if result.entry is not None:
            print(json.dumps({name: result.entry}, indent=2, ensure_ascii=False))
    elif verb:
        backup = f" (backup: {result.backup})" if result.backup else ""
        print(f"{result.client}: {result.action} {name!r} in {result.path}{backup}")
    elif result.action == "unchanged":
        print(f"{result.client}: {name!r} already up to date in {result.path}")
    else:
        print(f"{result.client}: no {name!r} entry in {result.path}")


def cmd_install(args: argparse.Namespace) -> int:
    return _for_clients(
        args,
        lambda client: clients.install(
            client,
            name=args.name,
            profile=args.profile,
            scope=args.scope,
            project_dir=args.project_dir,
            dry_run=args.dry_run,
            config_path=args.config,
        ),
    )


def cmd_uninstall(args: argparse.Namespace) -> int:
    return _for_clients(
        args,
        lambda client: clients.uninstall(
            client, name=args.name, scope=args.scope, project_dir=args.project_dir, dry_run=args.dry_run
        ),
    )


def cmd_doctor(args: argparse.Namespace) -> int:
    path = _config_path(args)
    try:
        config = load_config(path)
    except ConfigError as exc:
        print(f"FAIL config: {exc}")
        return EXIT_USAGE
    print(f"ok   version {version_string()}")
    print(f"ok   config {path}" + ("" if path.exists() else " (missing; run `mcp-switchboard init`)"))
    days = config.settings.event_retention_days
    if config.settings.events:
        print(f"ok   events {events_dir()} (kept {f'{days} days' if days else 'forever'})")
    else:
        print("--   events disabled (settings.events = false)")
    catalog = Catalog()
    problems = 0
    for spec in config.servers.values():
        if not spec.enabled:
            print(f"--   {spec.name}: disabled")
            continue
        issues = []
        try:
            resolved = spec.resolved()
        except ConfigError as exc:
            issues.append(str(exc))
        else:
            if resolved.transport == "stdio" and not shutil.which(resolved.command or ""):
                issues.append(f"command not found: {resolved.command}")
        state, count, error = _catalog_state(catalog, spec)
        detail = f"{count} tools cached" if state == "indexed" else f"catalog {state}"
        if error:
            detail += f": {error.splitlines()[0][:120]}"
        if not spec.description:
            detail += "; no description (hurts routing)"
        problems += bool(issues)
        print(f"{'FAIL' if issues else 'ok  '} {spec.name}: {'; '.join([*issues, detail])}")
    for line in _peer_report(config):
        print(line)
    pin_lists = {"pin": config.pins, **{f"profiles.{p}.pin": pins for p, pins in config.profile_pins.items()}}
    for where, pins in pin_lists.items():
        for pin in pins:
            label = _pin_label(config, catalog, pin)
            if label != "ok" and not label.endswith(" tools"):
                print(f"warn {where}: {pin}: {label} (not listed until it is)")
    for client in clients.CLIENTS:
        for scope in ("user", "project"):
            try:
                target = clients.client_target(client, scope=scope)
            except clients.ClientError:
                continue  # t3, or a scope the client doesn't have
            if not target.path.exists():
                continue
            try:
                entries = clients.read_client_entries(client, scope=scope)
            except clients.ClientError as exc:
                print(f"warn {client} ({scope}): {exc}")
                continue
            gateway = [n for n, e in entries.items() if isinstance(e, ServerSpec) and clients.is_gateway_spec(e)]
            movable = [n for n, e in entries.items() if isinstance(e, ServerSpec) and n not in gateway]
            kept = {n: e for n, e in entries.items() if isinstance(e, str)}
            status = f"gateway installed as {', '.join(gateway)}" if gateway else "gateway NOT installed"
            print(f"{'ok  ' if gateway else 'warn'} {client} ({scope}, {target.path}): {status}")
            if movable:
                scope_flag = " --scope project" if scope == "project" else ""
                fix = f"mcp-switchboard import --from {client}{scope_flag} --remove"
                print(f"     still loads directly: {', '.join(movable)} -> `{fix}`")
            for name, reason in kept.items():
                print(f"     still loads directly: {name} (stays there: {reason})")
    try:
        for project, local in clients.claude_local_servers().items():
            print(f"warn {_local_scope_note(project, local)}")
        for name, missing in clients.codex_unforwarded_vars(config).items():
            print(f"warn {_codex_env_note(name, missing)}")
    except clients.ClientError as exc:
        print(f"warn {exc}")
    return EXIT_RUNTIME if problems else EXIT_OK


PEER_EVENTS_ENV = "MCP_SWITCHBOARD_PEER_EVENTS"
PEER_SCAN_DAYS = 3  # newest date folders read per peer
PEER_SCAN_FILES = 40  # newest event files read per date folder


def peer_event_dirs(config: Config) -> list[str]:
    """Other machines' mirrored event dirs: ``$MCP_SWITCHBOARD_PEER_EVENTS`` (os.pathsep-separated)
    plus ``settings.peer_event_dirs``."""
    from_env = [d.strip() for d in os.environ.get(PEER_EVENTS_ENV, "").split(os.pathsep) if d.strip()]
    return list(dict.fromkeys([*from_env, *config.settings.peer_event_dirs]))


def latest_gateway_start(directory: Path) -> dict[str, Any] | None:
    """The newest ``gateway_start`` event under ``directory/<YYYY-MM-DD>/*.jsonl`` (bounded scan)."""
    dated = (d for d in directory.iterdir() if d.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", d.name))
    days = sorted(dated, reverse=True)
    best: dict[str, Any] | None = None
    for day in days[:PEER_SCAN_DAYS]:
        files = sorted(day.glob("*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)[:PEER_SCAN_FILES]
        for path in files:
            try:
                with path.open("rb") as fh:
                    for raw in fh:
                        if b'"gateway_start"' not in raw:
                            continue
                        event = json.loads(raw)
                        if event.get("event") == "gateway_start" and str(event.get("ts", "")) > str(
                            (best or {}).get("ts", "")
                        ):
                            best = event
                        break  # one gateway_start per file (its first line)
            except (OSError, ValueError):
                continue
        if best is not None:
            return best
    return best


def _peer_report(config: Config) -> list[str]:
    """doctor lines: the version/build each peer machine last started, warning on a mismatch."""
    lines = []
    for raw in peer_event_dirs(config):
        directory = Path(raw).expanduser()
        try:
            event = latest_gateway_start(directory) if directory.is_dir() else None
        except OSError as exc:
            lines.append(f"warn peer {raw}: cannot read: {exc}")
            continue
        if event is None:
            lines.append(f"warn peer {raw}: no gateway_start found (missing, unreachable or empty)")
            continue
        version, build = event.get("version"), event.get("build")
        seen = f"{version} (build {build or 'unknown'}) at {event.get('ts')}"
        if version != __version__ or build != build_id():
            lines.append(f"warn peer {raw}: last gateway ran {seen}; this machine has {version_string()}")
        else:
            lines.append(f"ok   peer {raw}: same version and build ({seen})")
    return lines


def cmd_init(args: argparse.Namespace) -> int:
    path = _config_path(args)
    if path.exists():
        print(f"{path} already exists; left untouched.")
        return EXIT_OK
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STARTER_CONFIG, encoding="utf-8")
    print(f"Wrote starter config to {path}")
    print(
        "Next: `mcp-switchboard import --from claude --remove` or `mcp-switchboard add ...`, then `install`."
    )
    return EXIT_OK


# --------------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        type=Path,
        metavar="PATH",
        help="config file (default: $MCP_SWITCHBOARD_CONFIG or ~/.mcp-switchboard/config.toml)",
    )
    # For nested subcommands (`pin add ... --config P`): SUPPRESS keeps an earlier --config.
    nested = argparse.ArgumentParser(add_help=False)
    nested.add_argument("--config", type=Path, metavar="PATH", default=argparse.SUPPRESS, help="config file")
    scoped = argparse.ArgumentParser(add_help=False)
    scoped.add_argument("--scope", choices=("user", "project"), default="user")
    scoped.add_argument(
        "--project-dir", type=Path, metavar="DIR", help="project root for --scope project (default: cwd)"
    )

    parser = argparse.ArgumentParser(
        prog="mcp-switchboard",
        description="Lazy-loading MCP gateway: one entry in every agent, servers started on demand.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version_string()}")
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def command(
        name: str, func: Callable[[argparse.Namespace], int], help: str, *parents: argparse.ArgumentParser
    ) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help, description=help, parents=[common, *parents])
        p.set_defaults(func=func)
        return p

    p = command("serve", cmd_serve, "run the gateway over stdio (what clients launch)")
    p.add_argument("--profile", help="expose only the servers of this [profiles.<name>]")

    p = command("list", cmd_list, "list configured servers and their catalog state")
    p.add_argument("--json", action="store_true", help="machine-readable output")

    p = command("index", cmd_index, "start servers, cache their tool lists, stop them")
    p.add_argument("servers", nargs="*", metavar="SERVER", help="default: all enabled servers")
    p.add_argument("--force", action="store_true", help="re-index even if the cache is fresh")

    p = command("search", cmd_search, "search cached tools (never starts servers)")
    p.add_argument("query", nargs="+")
    p.add_argument("--server", help="restrict to one server")
    p.add_argument("--limit", type=int, default=8)
    p.add_argument("--explain", action="store_true", help="show score parts, matched terms and confidence")

    p = command("pin", cmd_pin, "list tools natively in every client (top-level `pin` list)")
    pin_sub = p.add_subparsers(dest="pin_cmd", required=True, metavar="ACTION")
    pin_sub.add_parser("list", help="show pins and whether they resolve", parents=[nested])
    for action, help in (("add", "pin SERVER__TOOL or SERVER (all its tools)"), ("remove", "unpin")):
        q = pin_sub.add_parser(action, help=help, description=help, parents=[nested])
        q.add_argument("specs", nargs="+", metavar="SPEC")
    q = pin_sub.add_parser("top", help="pin the N most-called tools from the event log", parents=[nested])
    q.add_argument("n", type=int, metavar="N")
    q.add_argument("--since", metavar="WHEN", help="e.g. 7d, 30d or an ISO date (default: settings.usage_window_days)")
    q.add_argument("--replace", action="store_true", help="replace the pin list instead of adding to it")

    p = command("bench", cmd_bench, "estimate schema tokens: every server loaded eagerly vs. the switchboard")
    p.add_argument("--live", action="store_true", help="also start each server once: cold start and list latency")
    p.add_argument("--json", action="store_true", help="machine-readable output")

    p = command("tools", cmd_tools, "list a server's tools, or show full schemas of named tools")
    p.add_argument("server")
    p.add_argument("tools", nargs="*", metavar="TOOL")

    p = command("call", cmd_call, "call one tool (starts the server, calls, stops)")
    p.add_argument("server")
    p.add_argument("tool")
    p.add_argument("--args", default="{}", metavar="JSON", help="arguments as a JSON object")

    p = command("events", cmd_events, "show the gateway event log (calls, server starts/stops, errors)")
    p.add_argument("--server", help="only events of this upstream server")
    p.add_argument("--since", metavar="WHEN", help="e.g. 30m, 1h, 2d, or an ISO date/time (default: last lines)")
    p.add_argument(
        "-n", "--lines", type=int, default=DEFAULT_EVENT_LINES, help="without --since: show this many (default: 50)"
    )
    p.add_argument("--follow", "-f", action="store_true", help="keep printing new events (Ctrl+C to stop)")
    p.add_argument("--json", action="store_true", help="raw JSON lines")

    p = command("add", cmd_add, "add a server to the config")
    p.add_argument("name")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--command", help="executable for a stdio server")
    target.add_argument("--url", help="URL of an http/sse server")
    p.add_argument(
        "--arg", action="append", metavar="A", help="command argument, repeatable (use --arg=-y for dashes)"
    )
    p.add_argument("--transport", choices=("stdio", "http", "sse"), help="default: inferred")
    p.add_argument("--description", default="", help="what the server is for (drives routing)")
    p.add_argument("--tag", action="append", metavar="T")
    p.add_argument("--env", action="append", metavar="K=V", help="environment, ${VAR} allowed")
    p.add_argument("--header", action="append", metavar="K=V", help="HTTP header, ${VAR} allowed")
    p.add_argument("--cwd", help="working directory for a stdio server")
    p.add_argument("--replace", action="store_true", help="overwrite an existing server of that name")

    p = command("remove", cmd_remove, "remove a server from the config")
    p.add_argument("name")

    p = command("import", cmd_import, "copy a client's MCP servers into the config", scoped)
    p.add_argument("--from", dest="client", required=True, choices=clients.CLIENTS)
    p.add_argument("--only", nargs="+", metavar="NAME", help="import only these entries")
    p.add_argument("--remove", action="store_true", help="remove imported servers from the client")
    p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")

    for name, func, help in (
        ("install", cmd_install, "register the gateway with a client ('all' = every detected client)"),
        ("uninstall", cmd_uninstall, "remove the gateway entry from a client"),
    ):
        p = command(name, func, help, scoped)
        p.add_argument("client", choices=(*clients.CLIENTS, "all"))
        p.add_argument(
            "--name", default="switchboard", help="entry name in the client (default: %(default)s)"
        )
        p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
        if name == "install":
            p.add_argument("--profile", help="pass --profile to the gateway")

    command("doctor", cmd_doctor, "check config, server commands, env vars, catalog and clients")
    command("init", cmd_init, "write a commented starter config if none exists")
    return parser


def _unwrap(exc: BaseException) -> BaseException:
    """Innermost exception of single-member exception groups (anyio task groups)."""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # --help / --version / usage errors
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    if args.cmd != "serve":  # serve's stdout carries MCP frames only
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, io.TextIOWrapper):
                stream.reconfigure(errors="replace")
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return EXIT_RUNTIME
    except Exception as exc:  # noqa: BLE001 - every failure becomes a concise stderr line
        inner = _unwrap(exc)
        usage = isinstance(inner, ConfigError | clients.ClientError | UsageError)
        _err(f"error: {inner}")
        return EXIT_USAGE if usage else EXIT_RUNTIME
