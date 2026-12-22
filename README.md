# mcp-switchboard

[![CI](https://github.com/Criptic/mcp-switchboard/actions/workflows/ci.yml/badge.svg)](https://github.com/Criptic/mcp-switchboard/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/mcp-switchboard-gateway.svg)](https://pypi.org/project/mcp-switchboard-gateway/)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/Criptic/mcp-switchboard/blob/main/LICENSE)

**One MCP server in your agent's config instead of all of them.** mcp-switchboard is a
lazy-loading MCP gateway: your agent (Claude Code, Codex, Gemini CLI, Cursor, VS Code,
T3 Code, …) sees a short directory of your MCP servers and a few small meta-tools to search,
describe and call their tools. The real MCP servers are started only when one of their tools is
actually needed, kept warm for a while, and stopped again when idle.

```sh
uv tool install mcp-switchboard-gateway   # provides the `mcp-switchboard` command
mcp-switchboard init
mcp-switchboard import --from claude --remove
mcp-switchboard install claude
```

## Why

Every MCP server you configure costs you twice, in every agent session:

- **Context**: each server's full tool list (names, descriptions, JSON schemas) is loaded into
  the model's context up front. Ten servers can mean 100+ tools and tens of thousands of tokens
  spent before you type anything, and more tools make it harder for the model to pick the right one.
- **Processes**: every stdio server is spawned at startup (`npx`, `uvx`, browsers, DB drivers),
  in every agent and every session, even if none of its tools is called.

## How it works

```
 Claude Code ─┐                       ┌───────── mcp-switchboard serve ──────────┐
 Codex ───────┤  one MCP entry:       │ instructions: 1-line directory per server │
 Cursor ──────┼─ "switchboard" ──────▶│ tools: list_servers  search_tools         │
 Gemini CLI ──┤  (stdio)              │        describe_tools  call_tool  …       │
 VS Code ─────┘                       └───────┬──────────────────┬───────────────┘
                                              │ search/describe   │ call_tool(server, tool, args)
                                              ▼                   ▼
                              ~/.mcp-switchboard/cache/     start on first use ─▶ github (npx …)
                                   catalog.json             keep warm, stop      postgres (uvx …)
                              (tool schemas, on disk:       after idle_timeout   linear (https …)
                               searching spawns nothing)
```

1. The gateway reads one config file (`~/.mcp-switchboard/config.toml`) listing your servers.
2. Agents see only a short directory (one line per server, from its `description` and `tags`)
   and a few small meta-tools. No upstream schemas sit in the context.
3. The agent searches (`search_tools`), reads the schemas it needs (`describe_tools`) and calls
   through the gateway (`call_tool`). A server is started only at that point, kept warm for
   `idle_timeout`, then stopped.
4. Each server's tool list is cached on disk the first time it is indexed, so searching never
   needs to start anything. The cache is invalidated when the server's launch config changes.

## Real-world numbers

One user's measurements, from the gateway's event log and the agents' session logs
(anonymized):

- **Setup:** 2 machines (a Windows PC and a Linux workstation), 3 agent apps (Claude Code,
  Codex, Antigravity), 4 MCP servers (Blender, Google Colab, a smart-speaker server, a GPU job
  scheduler), 6 days (Dec 16–21, 2026), 282 agent sessions, 813 tool calls.
- **Total:** loading every server's tools directly would have cost **~11.6 million tokens** at
  session start. Through the switchboard it was ~0.39 million for its own tool list plus ~0.28
  million for on-demand lookups: **~10.9 million tokens saved (94%)**.
- **Per session with all 4 servers:** ~56,600 tokens of tool definitions loaded directly vs
  **~1,600** through the switchboard (97% less).
- **v0.4 changes** (replayed over the same week, together with a slimmer GPU scheduler tool
  schema): **~0.4 million tokens fewer**. On-demand lookups went from ~278k to ~62k tokens,
  oversized results were trimmed by ~165k tokens, a 5 s read cache avoided ~22k tokens, there
  was ~7 minutes less waiting for server start-up (HTTP instead of a local stdio proxy), and 14
  bad calls were answered before any server started.

Caveats:

- Tool definitions are re-sent with every model request, so per-session counts are a floor.
- Tokens are estimated as characters / 4.
- The total is lower than 282 × 55,000 because many sessions ran with only 1 to 3 of the servers
  configured.
- One server, the GPU scheduler, made up ~43,600 of the 56,600 tokens. Its schema has since been
  slimmed down; the same four servers now need ~21,000 tokens loaded directly.
- The baseline is a client that loads every tool list up front. Clients with deferred tool loading
  avoid part of it already (see [Limitations](#limitations)).
- Idle sessions (no tool calls) are counted; direct loading would have charged them too.

Measure your own setup with `mcp-switchboard bench` (see [Benchmark](#benchmark)).

## Install

Python 3.12+. The PyPI package is **`mcp-switchboard-gateway`**; the command it installs is
`mcp-switchboard`.

```sh
uv tool install mcp-switchboard-gateway
# or
pipx install mcp-switchboard-gateway
# or the latest source
uv tool install git+https://github.com/Criptic/mcp-switchboard
mcp-switchboard --version
```

Mind the name: `mcp-switchboard` on PyPI is an unrelated project.

## Quick start

```sh
# 1. Create the config and move your existing servers into it
mcp-switchboard init
mcp-switchboard import --from claude --remove --dry-run   # look first
mcp-switchboard import --from claude --remove             # also: codex, cursor, gemini, vscode
#   -> edit ~/.mcp-switchboard/config.toml and give each server a good `description`
mcp-switchboard add github --command npx --arg=-y --arg @modelcontextprotocol/server-github \
    --description "GitHub: repos, issues, pull requests, code search" --env 'GITHUB_PERSONAL_ACCESS_TOKEN=${GITHUB_TOKEN}'

# 2. Index the tool catalogs once (starts each server, caches its tools, stops it)
mcp-switchboard index

# 3. Register the gateway with your agents and check everything
mcp-switchboard install claude       # also: codex, gemini, cursor, vscode, t3
mcp-switchboard install all          # every client detected on this machine
mcp-switchboard doctor
```

Every client file is backed up to `~/.mcp-switchboard/backups/` before it is changed, and only
the MCP server section is edited (other JSON keys and TOML comments are kept). Every command
that writes client files takes `--dry-run`.

**The command clients launch.** `install` writes the absolute path of the installed
`mcp-switchboard` executable (e.g. `~/.local/bin/mcp-switchboard` after `uv tool install`), so
it works without a shell, also on Windows. If the package is not installed as a tool but run from
a source checkout, it writes `uv run --directory <checkout> mcp-switchboard serve`; otherwise
`uvx --from mcp-switchboard-gateway mcp-switchboard serve`.

### What `install` writes

| client | file (`--scope user` / `--scope project`) | entry |
|---|---|---|
| `claude` | `~/.claude.json` / `<project>/.mcp.json` (`mcpServers`) | `{"type": "stdio", "command": …, "args": ["serve"], "env": {}}` |
| `codex` | `$CODEX_HOME/config.toml` or `~/.codex/config.toml` | `[mcp_servers.switchboard]` with `command`, `args`, `startup_timeout_sec`, `tool_timeout_sec`, `env_vars` |
| `cursor` | `~/.cursor/mcp.json` / `<project>/.cursor/mcp.json` | `{"command": …, "args": […]}` |
| `gemini` | `~/.gemini/settings.json` / `<project>/.gemini/settings.json` | `{"command": …, "args": […], "timeout": ms}` |
| `vscode` | project only: `<project>/.vscode/mcp.json` (`servers`) | `{"type": "stdio", "command": …, "args": […]}` |
| `t3` | none: prints what to enter in T3 Code's MCP settings | |

The Codex `tool_timeout_sec` and Gemini `timeout` are set to `startup_timeout + call_timeout + 30`
seconds of the slowest enabled server (per-server overrides count), because a proxied call may first
have to start its upstream. Re-run `install` after raising a server's timeouts, then restart the client.

Re-running `install` updates the command and timeouts but keeps keys you added to the entry.
With `$MCP_SWITCHBOARD_CONFIG` set, `install` writes `--config <path>` into the entry, since a
client may not pass that variable on.

**Codex and environment variables.** Codex starts MCP servers with only a few system variables
(`PATH`, `USERPROFILE`, `APPDATA`, …). `install codex` therefore lists in `env_vars` every variable
your switchboard config references as `${VAR}` (plus `MCP_SWITCHBOARD_HOME` if set). If an upstream
reads a token from its inherited environment, reference it in the config
(`env = { GITHUB_TOKEN = "${GITHUB_TOKEN}" }`) and re-run `install codex`; `doctor` warns when the
Codex entry misses a variable. Or put the token in `secrets.env` (below), which the gateway reads
itself.

## Config reference

`~/.mcp-switchboard/config.toml` (override with `--config PATH` or `$MCP_SWITCHBOARD_CONFIG`;
state dir `$MCP_SWITCHBOARD_HOME`). A complete commented example is in
[`examples/config.toml`](https://github.com/Criptic/mcp-switchboard/blob/main/examples/config.toml).

```toml
pin = ["blender__get_scene_info", "github__get_issue"]   # top-level, before any table: see Pinned tools

[settings]
idle_timeout = 600        # seconds idle before an upstream is stopped (0 = never)
startup_timeout = 60      # spawn + initialize + tools/list
call_timeout = 300        # per tools/call
expose = "discovery"      # "discovery" | "activate"
max_running = 8           # LRU-stop idle upstreams beyond this many
events = true             # event log for monitoring (see Event log)
event_retention_days = 30 # older event logs are deleted on gateway start (0 = keep forever)
forward_instructions = true  # show a server's usage notes with its first call result
result_budget_bytes = 32768  # larger call results are spooled to disk and paged (0 = never)
spool_ttl_hours = 24      # how long spooled / detached results are kept
detach_max = 8            # concurrent call_tool(detach=true) calls per gateway
breaker_failures = 3      # failed starts in a row that open a server's circuit breaker
breaker_cooldown = 30     # seconds it stays open (then one retry is allowed)
usage_boost = 0.5         # score x (1 + usage_boost*log1p(successful calls)), at most x2 (0 = off)
usage_window_days = 30    # calls counted for usage ranking and `pin top` (0 = whole log)
peer_event_dirs = []      # other machines' mirrored event dirs: `doctor` compares their version/build
serve_skills = true       # offer skills to clients that support them (see Skills over MCP)
generate_skills = false   # also generate one skill per server
skill_dirs = []           # folders of your own skills, <dir>/<name>/SKILL.md (relative to this file)

[aliases]                 # search vocabulary: a query word (or phrase) also matches its expansion
k8s = "kubernetes"
nb = "notebook"

[servers.github]
description = "GitHub: repos, issues, pull requests, code search"   # agents route on this
tags = ["git", "pr", "issues"]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]
env = { GITHUB_PERSONAL_ACCESS_TOKEN = "${GITHUB_TOKEN}" }
# cwd, idle_timeout, startup_timeout, call_timeout, keep_alive, enabled,
# allow_tools = ["*"], deny_tools = ["delete_*"]   (fnmatch globs; deny wins)
# dynamic_tools = true   (tool set changes at runtime: re-list after every call)
# validate_arguments = false   (default true: check call_tool arguments against the cached schema first)
# read_cache_seconds = 10      (default 0 = off: reuse results of identical read-only calls this long)
# skill = true                 (generated skill for this server; default: settings.generate_skills)

[servers.team-tools]
description = "Internal team tools: deployments, feature flags, on-call schedule"
url = "https://mcp.example.com/mcp"   # transport "http" inferred; "sse" must be set explicitly
headers = { Authorization = "Bearer ${MY_TOKEN}" }

[profiles.codex]                     # `serve --profile codex` exposes only these
servers = ["github"]
pin = ["github__create_pull_request"]   # optional: replaces the top-level pin list
```

Unknown keys, servers and pins are rejected with a "did you mean" hint. `${VAR}` and
`${VAR:-default}` are expanded in `command`, `args`, `env`, `cwd`, `url` and `headers` when a
server is started, never when the file is loaded, so secrets are never written to the cache.
Server names: letters, digits, `_`, `-` (max 48).

### secrets.env

Values can also come from `~/.mcp-switchboard/secrets.env` (`KEY=VALUE` lines, `#` comments; the
process environment wins):

```sh
# ~/.mcp-switchboard/secrets.env
MY_TOKEN=...
GITHUB_TOKEN=...
```

With `headers = { Authorization = "Bearer ${MY_TOKEN}" }` the secret is then in neither the
config nor any agent app's settings. Keep the file private (`chmod 600 ~/.mcp-switchboard/secrets.env`
on macOS/Linux). It is read every time a
server starts, so edits need no restart. See [SECURITY.md](https://github.com/Criptic/mcp-switchboard/blob/main/SECURITY.md).

### What `import` moves, and what it leaves

Values keep their meaning: the client's own variable references (`${VAR}`, Gemini's `$VAR`,
Cursor/VS Code `${env:VAR}`, Codex `env_vars` and `bearer_token_env_var`) become `${VAR}`,
`${workspaceFolder}` becomes the project directory (`--scope project`), and any other `$` is kept
literal (written as `$$`). Entries that would not work behind the gateway are skipped with a reason
and stay in the client: remote servers without static auth headers (the client does OAuth for
them, e.g. Notion, Linear, Sentry), `headersHelper` or OAuth settings, `envFile`, and editor inputs
such as `${input:api-key}`.

### Config hot-reload

A running gateway notices when `config.toml` changes (one `stat` per request) and applies it:
new servers can be called right away, removed or disabled servers are stopped, a server whose
launch changed (command, args, env, url, headers, allow/deny lists) is stopped and starts again
with the new settings on its next use, and other changes (descriptions, timeouts, settings) apply
in place. A config that does not parse is ignored: the gateway keeps the previous one, logs a
warning and shows the error in `list_servers` (`config_error`). The initialize instructions
(server directory) of a session already running are not updated; `list_servers`/`search_tools`
are. `settings.expose` needs a restart.

**Write good descriptions.** The directory line and `search_tools` are all the agent sees before it
picks a server. "GitHub: repos, issues, PRs, code search" works; "github" does not. Imported servers
have no description until you add one; `import` and `doctor` list them.

## Meta-tools

| tool | what it does | starts servers? |
|---|---|---|
| `list_servers()` | name, description, tags, status, cached tool count, last error | no |
| `search_tools(query, server?, limit?, with_schema?, with_output_schema?)` | ranked matches (server, tool, one-line summary) from the cache | no |
| `describe_tools(server, tools?, with_output_schema?)` | without `tools`: every tool's name + summary; with `tools`: full input schemas (output schemas only with `with_output_schema=true`; otherwise `has_output_schema: true`) | only if not yet indexed |
| `call_tool(server, tool, arguments?, detach?)` | checks the arguments against the cached schema, then proxies the call; returns the upstream result unchanged; large results are spooled | yes, on first use |
| `get_result(call_id, page?)` | a detached call's status/result, or a page of a spooled result | no |
| `list_resources(server)` | the server's resources, resource templates and prompts (from the cache) | only if not yet indexed |
| `read_resource(server, uri)` / `get_prompt(server, prompt, arguments?)` | proxied resources/read and prompts/get | yes, on first use |

Upstream failures (missing command, crash, timeout) come back as `isError` results starting with
`switchboard: `, naming the problem and the tail of that server's log
(`~/.mcp-switchboard/logs/<server>.log`). The gateway keeps serving. A server that crashed shows
as `stopped` with its `last_error` and restarts on the next call; `failed` means its last start
failed. Cached tools stay searchable after a failed start.

What the gateway adds to proxied results, and nothing else:

- **Usage notes.** Many servers send instructions when they start (Blender: how to script it, and
  to ask before a paid `render_cloud`). The gateway caches them, marks the server with
  `has usage notes` in the directory and `list_servers`, and the instructions tell the agent to
  read them with `describe_tools(server)` before the server's first call. They are shown once per
  session, appended to the first successful call of that server unless `describe_tools` already
  showed them. `forward_instructions = false` turns the appended block off.
- **Tool-set changes.** When a server's tools change during or right after a call, the result ends
  with `[switchboard] <server> tools changed: +a, -b. Use describe_tools("<server>") to see them.`
- **Progress.** If the client asked for progress (`_meta.progressToken`), the upstream's progress
  notifications for that call are relayed under the client's token.
- **`_meta["io.mcp-switchboard/call"]`** = `{call_id, server, tool, duration_ms, cold_start}`, merged
  into the upstream's own `_meta`.

## Features

### Lazy start, idle stop

A server starts on the first `call_tool` (or `describe_tools` on a server that was never indexed),
concurrent callers share one start, and it is stopped after `idle_timeout` without calls
(`keep_alive = true` keeps it once started). Beyond `max_running` the least-recently-used idle
server is stopped. Stopping a stdio server stops its whole process tree (a Job Object on Windows,
a process group on macOS/Linux), so `npx` → `node` and similar chains never linger.

### Pinned tools

A few tools you use constantly can skip the search step: pinned tools are listed natively as
`<server>__<tool>` (real schema, `[server]` description prefix) in both expose modes. They come
from the cached catalog only, so pinning never starts a server at startup; calling one starts the
server as usual. A pin is `"server__tool"` or `"server"` (all its tools); a profile's `pin`
replaces the top-level list.

```sh
mcp-switchboard pin add blender__get_scene_info github   # writes the top-level `pin` list, comments kept
mcp-switchboard pin list                                 # and whether each pin resolves in the cache
mcp-switchboard pin top 5 --since 30d [--replace]        # pin the 5 most-called tools from the event log
mcp-switchboard pin remove github
```

### Large results (paging/spool) and detached calls

A result whose content exceeds `result_budget_bytes` is cut into pages and written to
`~/.mcp-switchboard/spool/<call_id>.json`; the agent gets a ~2 KB preview and
`call get_result(call_id="…", page=1..P)` (text in ≤8 KB pages, each image/audio/resource its own
page, structuredContent as JSON text after the content). A pinned or activated tool that declares
an `outputSchema` always keeps its structuredContent inline (clients require it).

`call_tool(..., detach=true)` returns `{"call_id", "status": "accepted"}` at once and runs the call
in the background (still bounded by `call_timeout`, at most `detach_max` at a time);
`get_result(call_id)` answers `pending`, `done`, `failed` or `unknown`.

> **Large results are stored at rest.** Spooled results stay on disk, unencrypted, under
> `~/.mcp-switchboard/spool` (or `$MCP_SWITCHBOARD_HOME/spool`) for `spool_ttl_hours` (default 24;
> `0` keeps them forever), readable by anything running as your user. Error results are scrubbed of
> secret-looking text before they are written; ordinary results are written as returned. Set
> `result_budget_bytes = 0` to never spool.

### Search: one-step resolve, usage ranking, aliases

`search_tools` answers `{"confidence": "confident"|"ambiguous"|"no_match", "hits": [...]}`, each
hit with `why` (matched `field:term` pairs such as `name:screenshot`). `with_schema=true` attaches
`input_schema` and `required` to the top hit (confident) or the top 3 (ambiguous), so a clear match
can be called without `describe_tools`.

Tools that were called successfully (from the event log, last `usage_window_days`) rank higher
(score × `1 + usage_boost * log1p(calls)`, at most doubled), but only among tools that match the
query on their own: usage reorders results, it never adds unrelated ones, and it never makes a
match look more certain.

`[aliases]` maps your words to the servers' vocabulary (`k8s = "kubernetes"`); `pull-req`,
`pull_req`, `pullReq` and `"pull req"` are the same key. `mcp-switchboard search QUERY --explain`
prints each hit's score parts and why it matched.

### Argument pre-validation

`call_tool` checks the arguments against the cached input schema first and answers wrong calls in
one line plus the expected signature, without starting anything:

```
switchboard: invalid arguments for jobs.get_history: missing required 'model_or_family'; unexpected 'model' (did you mean 'model_or_family'?). Expected:
  model_or_family: string (required)
  days: integer
```

It is conservative: only missing required keys, unknown keys (when the schema forbids them, or
when they look like a missing required key), clearly wrong top-level types (numeric strings,
`"true"` and JSON-encoded objects pass) and string enums are rejected; nested values are left to
the upstream. Opt out per server with `validate_arguments = false`. Unknown tool and server names
get a "did you mean" that understands tool-name vocabulary (`list_jobs` suggests `get_job` and
`list_queue`).

### Read cache and polling hint

With `read_cache_seconds = N` on a server, identical calls of tools annotated `readOnlyHint: true`
within N seconds are answered from the gateway's memory (`cached: true` in `_meta` and in the
event). Errors and tools without `readOnlyHint` are never cached; the cache is per gateway process
and bounded. When the same read-only call repeats 5 times within 2 minutes and the server has a
tool whose name contains `wait`, the result gets a one-line tip to use it instead of polling.

### Circuit breaker

After `breaker_failures` failed starts in a row a server fails fast for `breaker_cooldown` seconds
(`error_kind: "breaker_open"`, with the last start error and the time to the retry); then one start
is tried, and success closes it. Errors from tools of a running server do not count.

### Resources, prompts and elicitation

Indexing also caches a server's resources, resource templates and prompts. `list_resources`,
`read_resource` and `get_prompt` reach them. If the client supports elicitation, upstreams may ask
the user for input during a call; the gateway relays the question and returns the answer (bounded
by the call's `call_timeout`).

### Skills over MCP

The gateway serves [Agent Skills](https://agentskills.io/) through the MCP
[Skills extension](https://modelcontextprotocol.io/extensions/skills/overview)
(`io.modelcontextprotocol/skills`). Listing skills never starts a server.

| skills | URI | where they come from |
|---|---|---|
| generated (off by default) | `skill://switchboard/<server>/SKILL.md` | one per server: its description, how to reach it through the meta-tools, cached usage notes and tool list |
| your own | `skill://switchboard-local/<name>/…` | every `<dir>/<name>/SKILL.md` below a `settings.skill_dirs` folder, with all files next to it |
| upstream | `skill://<server>/…` | skills a server publishes itself; cached when it is indexed, files are read from it (starting it if needed) |

```toml
[settings]
skill_dirs = ["~/agent-skills"]   # relative paths start at the config file's folder
# generate_skills = true          # one generated skill per server
# serve_skills = false            # turns all skills off

[servers.github]
skill = true                      # a generated skill for this server only (false: never)
```

Generated skills are off by default: a client lists every skill's name and description up front (about
120 tokens per server), and they mostly repeat what the server directory and `describe_tools` already say.

- Skills that break the [format](https://agentskills.io/specification) or the extension's limits
  (512 files, 16 MiB per skill) are left out, with the reason in `logs/gateway.log`. The folder name
  must equal the skill's `name`; hidden files are not served.
- **Clients.** Only clients that speak MCP 2026-07-28 and support the extension load the skills
  natively. In Claude Code these are, per
  [its docs](https://code.claude.com/docs/en/mcp#use-skills-from-mcp-servers), interactive sessions of
  v2.1.331 or later (not `claude -p`), with up to 100 skills shown per server; Team and
  Enterprise plans and cloud providers must turn MCP skills on first. For all other clients
  nothing changes: `list_servers` shows how many skills a server publishes, `list_resources(server)`
  lists them, and `read_resource` reads them (`server = "switchboard"` for generated and your own ones).
- Upstream skills appear once their server was started or indexed by 0.5.0 or later. After an
  upgrade, run `mcp-switchboard index --force` to see them right away.
- A skill is instructions for the agent, written by whoever runs that server. The gateway checks their
  form, not their content; connect only servers you trust.

### Activate mode

With `expose = "activate"` the gateway also offers `activate_server(server)` and
`deactivate_server(server)`. An activated server's tools are listed natively as `<server>__<tool>`
with their real schemas, and the gateway sends `tools/list_changed`, so clients that refresh their
tool list can call them directly. Use it for a server you lean on for a whole session.

**Approvals.** In discovery mode every upstream call goes through the one `call_tool` tool, so a
client that approves per tool can no longer tell `get_issue` from `delete_repository`: "always
allow call_tool" allows every upstream tool. Block destructive tools with `deny_tools`, or use
activate mode or pins, where each upstream tool has its own `<server>__<tool>` name (and
annotations) and can be approved separately.

### Event log

The gateway writes a JSONL event log, so monitoring tools keep seeing which upstream tool an agent
really used (the agent itself only logs `call_tool`), plus what only the gateway knows: cold starts
and their latency, idle stops, crashes, failed starts.

- **Where:** `~/.mcp-switchboard/logs/events/<YYYY-MM-DD>/<gw>.jsonl`, one file per gateway process
  (several agents running at once never share a file).
- **What:** one JSON object per line, schema `v: 1`: `gateway_start`/`gateway_stop`,
  `upstream_start`, `upstream_start_failed`, `upstream_stop` (with `reason`), `tools_changed`,
  `meta` (the discovery meta-tools), `call` (`server`, `tool`, `args_digest`, `duration_ms`,
  `cold_start`, `is_error`, `error_kind`, …), `skills_list`/`skill_get`/`skill_read`,
  `config_reload` and more. The schema and the
  `args_digest` algorithm (with test vectors) are specified in [DESIGN.md](https://github.com/Criptic/mcp-switchboard/blob/main/DESIGN.md#a-event-log-for-external-monitoring-tools--schema-v1),
  together with how to link agent session logs to gateway events.
- **Privacy:** no results are logged and arguments only as a short redacted preview: values of
  secret-looking keys (`token`, `password`, `api_key`, `auth`, `cookie`, …) are replaced by `***`,
  secret-looking text inside strings (`Bearer …`, `sk-…`/`ghp_…` tokens, `?api_key=…`) is masked
  and long strings are cut. Error texts get the same masking.
- **Retention:** folders older than `event_retention_days` (30) are deleted when a gateway starts;
  `events = false` turns the log off. Writing never fails or slows a call.

```sh
mcp-switchboard events                         # the last 50 events, one line each
mcp-switchboard events --since 1h --server blender
mcp-switchboard events --follow                # keep printing new events (Ctrl+C)
mcp-switchboard events --json --since 2026-12-16   # raw lines
```

### doctor

`mcp-switchboard doctor` checks the version and build, the config, every server's command and
environment variables, the catalog, pins, the event log, and which clients have the gateway
installed or still load servers directly (with the `import` command to move them). With
`$MCP_SWITCHBOARD_PEER_EVENTS` or `settings.peer_event_dirs` pointing at other machines' mirrored
event dirs, it warns when they last ran another version or build.

### Benchmark

`mcp-switchboard bench` estimates the schema tokens (JSON length / 4) a client loads with every
server registered directly (`eager`: all tools/list plus initialize instructions) versus through
the switchboard (`lazy`: meta-tools + pins + instructions), per server, and what `describe_tools`
returns on demand. `--live` also starts each server once and reports its cold start and list
latency; `--json` for scripts. Servers never indexed count 0 (run `mcp-switchboard index` first).

## Servers that need care

**Blender** (an MCP server for Blender). Its long instructions (how to script Blender, ask before
paid cloud renders) reach the agent as usage notes with the first call, or in
`describe_tools("blender")`. Blender keeps its scene in the running app, so restarts of the MCP
server process are harmless; give it a generous `call_timeout` for renders and generations.

**Google Colab** (and similar servers whose tools appear only after something connects, here a
browser tab). Set both flags:

```toml
[servers.colab]
description = "Run Python in a Google Colab notebook runtime (GPU), files, packages"
command = "uvx"
args = ["git+https://github.com/googlecolab/colab-mcp"]   # not `colab-mcp`: that PyPI name is another project
dynamic_tools = true   # the notebook tools appear only after the connect tool; re-list after each call
keep_alive = true      # restarting loses the browser connection and the runtime state
startup_timeout = 180  # uvx resolves the git URL on every start: 1-2 min on a slow machine
call_timeout = 180     # the connect tool blocks up to a minute (it sends progress meanwhile)
```

With `dynamic_tools` the gateway re-lists the server's tools after every call (bounded to 5 s) and
before `search_tools`/`describe_tools` on it, so new tools become callable right away and the
agent is told about them. `keep_alive` keeps the idle reaper and `max_running` away from it.

## Profiles

Give different agents different subsets of servers:

```toml
[profiles.codex]
servers = ["github", "filesystem"]
```

```sh
mcp-switchboard install codex --profile codex   # the Codex entry runs `serve --profile codex`
```

## CLI

```
serve [--profile P]                 run the gateway over stdio (what clients launch)
list [--json]                       servers and catalog state
index [SERVER ...] [--force]        start, cache tool lists, stop
search QUERY [--server S] [--limit N] [--explain]
                                    cached search (aliases + usage ranking); --explain shows scores
pin list | add SPEC... | remove SPEC... | top N [--since 30d] [--replace]
                                    tools listed natively in every client (SPEC = server or server__tool)
bench [--live] [--json]             schema tokens eager vs. lazy vs. describe (+ cold start / list latency)
tools SERVER [TOOL ...]             tool summaries, or full schemas of named tools
call SERVER TOOL [--args JSON]      one call (starts, calls, stops)
events [--server S] [--since 1h|ISO] [-n N] [--follow] [--json]
                                    the gateway event log (calls, starts, stops, errors)
add NAME (--command CMD [--arg=A]... | --url URL) [--description D] [--tag T]...
         [--env K=V]... [--header K=V]... [--cwd DIR] [--transport T] [--replace]
remove NAME
import --from CLIENT [--scope user|project] [--project-dir DIR] [--only NAME...] [--remove] [--dry-run]
install CLIENT|all [--profile P] [--scope ...] [--name switchboard] [--dry-run]
uninstall CLIENT|all [--scope ...] [--name switchboard] [--dry-run]
doctor                              version/build, peers, config, event log, commands, env vars, catalog, pins, clients
init                                write a commented starter config
```

Every command accepts `--config PATH`. Exit codes: `0` ok, `1` runtime error, `2` usage or config
error. Write an argument that starts with a dash as `--arg=-y`.

## Limitations

- **No sampling.** Upstream `sampling/createMessage` requests are not relayed (elicitation is).
- **No interactive OAuth.** Remote HTTP/SSE servers need static headers or tokens
  (`headers = { Authorization = "Bearer ${TOKEN}" }`). Servers that only support an OAuth login
  flow should stay registered directly in the client; `import` leaves them there, and an HTTP
  401/403 from an upstream is reported as "requires authentication".
- **One extra hop.** The model calls `search_tools` / `describe_tools` before its first call to a
  server. That is a few hundred tokens instead of every schema in every session.
- **Clients with their own deferred tool loading** (for example Claude Code's tool search) already
  keep schemas out of the context, but they still start every configured server. Behind the
  gateway, upstream processes are only started when a call needs them.
- Client JSON files may contain comments and trailing commas (JSONC) for reading; a file with
  comments is never rewritten: `install`/`import --remove` stop and print the change to make by hand.
- Claude Code's per-project "local" servers (`claude mcp add` without `-s`) in `~/.claude.json` are
  not imported; `doctor` and `import --from claude` list them with how to move them.

## Related projects

The v0.3 features (pins, result spooling, detached calls, one-step resolve, usage ranking,
aliases, circuit breaker, elicitation relay, resources/prompts, benchmark) adopted ideas from other
lazy MCP gateways: mcphub, lazy-tool, mcpzip, Docker, mcp-lazy-proxy and Orca.

## Development

```sh
git clone https://github.com/Criptic/mcp-switchboard
cd mcp-switchboard
uv sync
uv run pytest -q
```

The design contract (module APIs, config format, event log schema) is in [DESIGN.md](https://github.com/Criptic/mcp-switchboard/blob/main/DESIGN.md);
see [CONTRIBUTING.md](https://github.com/Criptic/mcp-switchboard/blob/main/CONTRIBUTING.md) and [CHANGELOG.md](https://github.com/Criptic/mcp-switchboard/blob/main/CHANGELOG.md).

## License

[Apache-2.0](https://github.com/Criptic/mcp-switchboard/blob/main/LICENSE)
