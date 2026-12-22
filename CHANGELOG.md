# Changelog

All notable changes to this project. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/). Details of each version are in
[DESIGN.md](DESIGN.md).

## [0.5.1] - 2026-12-22

### Added
- First release on PyPI: `uv tool install mcp-switchboard-gateway`. `install` falls back to that name again
  when it finds no installed executable.

### Changed
- Generated per-server skills are now **off by default**: they cost about 120 tokens per server in every
  session and mostly repeat the server directory. Turn them on with `generate_skills = true`, or for one
  server with `skill = true`. Your own skills (`skill_dirs`) and the skills servers publish are still served.

## [0.5.0] - 2026-12-22

### Added
- **Skills over MCP** (`io.modelcontextprotocol/skills`), for clients on MCP 2026-07-28: `skills/list`,
  `skills/get` and `resources/read` serve one generated skill per server (`skill = false` turns one
  off), your own skills from `skill_dirs`, and the skills upstream servers publish, from the on-disk
  cache. `serve_skills = false` turns all of it off. Older clients get the same capabilities and tools
  as before.
- `list_servers` and `list_resources` show the skills a server publishes; `read_resource` reads every
  skill file, for clients without native skills.
- Events `skills_list`, `skill_get`, `skill_read`, `skills_indexed`; `upstream_start.reason = "skill"`.
- New dependency: PyYAML (skill frontmatter must be passed on exactly).

### Changed
- Install from git: `mcp-switchboard-gateway` is not on PyPI yet. `install` now falls back to
  `uvx --from git+https://github.com/Criptic/mcp-switchboard` instead of that unregistered name; re-run
  it if your client entry contains `--from mcp-switchboard-gateway`.

### Upgrade notes
- Upstream skills appear once their server was started or indexed by this version
  (`mcp-switchboard index --force`). A 0.4.0 gateway that shares the cache drops them when it writes
  it, so restart running agent sessions after the upgrade.

## [0.4.0] - 2026-12-21

First public release. Changes from an audit of 813 real tool calls:

### Added
- **Argument pre-validation**: `call_tool` checks arguments against the cached input schema before
  an upstream is started and answers in one line with the expected signature
  (`error_kind: "invalid_arguments"`); opt out per server with `validate_arguments = false`.
- **Config hot-reload**: a running gateway applies `config.toml` changes on the next request
  (new, removed, disabled and changed servers); an invalid file keeps the previous config and is
  reported as `config_error`. Event `config_reload`.
- **Read cache** (`read_cache_seconds` per server) for identical calls of `readOnlyHint` tools, and a
  polling hint that points to a server's `wait…` tool after repeated identical calls.
- Better "did you mean" for unknown tool and server names (shared words, tool-name synonyms,
  spelling).
- Build id: `--version`, `doctor` and `gateway_start` carry a hash of the package's source files;
  `doctor` compares the version/build of other machines' mirrored event dirs
  (`peer_event_dirs`, `$MCP_SWITCHBOARD_PEER_EVENTS`).
- `gateway_stop.reason`, also written on console close and at interpreter exit;
  `search_tools` meta events carry `confidence` and `top`.
- `bench` reports the on-demand `describe` cost and the outputSchema share no longer sent.

### Changed
- `describe_tools` leaves `outputSchema` out unless `with_output_schema=true`
  (`has_output_schema: true` says one exists). Pinned/activated tools keep it.
- The Python distribution is named `mcp-switchboard-gateway`; the command, import package, state
  directory and environment variables are unchanged.

### Fixed
- macOS/Linux: stopping a stdio server now always stops its whole process group, also when the
  server exited cleanly on stdin close (previously its own child processes could survive).

## [0.3.0]

Ideas adopted from other lazy MCP gateways.

### Added
- **Pinned tools** (`pin = [...]`, `mcp-switchboard pin list|add|remove|top`), listed natively as
  `<server>__<tool>` from the cached catalog in both expose modes.
- **Large-result spool** (`result_budget_bytes`, `spool_ttl_hours`) and **detached calls**
  (`call_tool(..., detach=true)`), both read with the new `get_result(call_id, page?)` meta-tool.
- **One-step resolve**: `search_tools` returns `confidence` and per-hit `why`; `with_schema=true`
  attaches input schemas to the top hits.
- **Usage-learned ranking** from the event log (`usage_boost`, `usage_window_days`).
- **Aliases** (`[aliases]`) and `mcp-switchboard search --explain`.
- **Circuit breaker** for servers that keep failing to start (`breaker_failures`, `breaker_cooldown`).
- **Elicitation relay** from upstreams to clients that support it.
- **Resources and prompts**: `list_resources`, `read_resource`, `get_prompt`.
- **`mcp-switchboard bench`**: schema tokens eager vs. lazy, optional live cold-start timing;
  `gateway_start.schema_tokens`.

## [0.2.0]

### Added
- **Event log** (`~/.mcp-switchboard/logs/events/<date>/<gw>.jsonl`, schema v1) for external
  monitoring tools: gateway, upstream lifecycle, meta-tool and call events with `args_digest`,
  redacted argument previews, retention; `mcp-switchboard events`.
- `_meta["io.mcp-switchboard/call"]` on every proxied result.
- **Usage notes**: upstream initialize instructions are cached and shown once per session.
- **Dynamic tool sets** (`dynamic_tools = true`) for servers whose tools appear at runtime.
- **Progress forwarding** for long calls.

## [0.1.0]

### Added
- The gateway: one config file, a compact server directory in the initialize instructions and the
  meta-tools `list_servers`, `search_tools`, `describe_tools`, `call_tool`.
- Lazy start, idle stop, `max_running`, `keep_alive`; stdio, streamable HTTP and SSE upstreams;
  `${VAR}` expansion at connect time.
- On-disk tool catalog with BM25-style search; allow/deny tool globs; profiles; activate mode.
- `install` / `uninstall` / `import` for Claude Code, Codex, Cursor, Gemini CLI, VS Code
  (instructions for T3 Code), with backups; `doctor`, `init`, `add`, `remove`, `index`, `tools`,
  `call`.

[0.5.1]: https://github.com/Criptic/mcp-switchboard/releases/tag/v0.5.1
[0.5.0]: https://github.com/Criptic/mcp-switchboard/commit/eda9e9a
[0.4.0]: https://github.com/Criptic/mcp-switchboard/commit/fdc093d
