# mcp-switchboard — design contract

A single MCP server ("the gateway") that every agent client (Claude Code, Codex, Cursor,
Gemini CLI, VS Code, T3 Code, …) registers **instead of** your individual MCP servers.
The gateway:

1. Knows the configured upstream servers from one config file.
2. Exposes only a handful of tiny meta-tools, so no upstream tool schemas sit in the
   model's context by default.
3. Starts (spawns / connects) an upstream server **only when a tool of it is actually
   needed**, keeps it warm for an idle window, then shuts it down.
4. Caches each upstream's tool catalog on disk, so searching never needs to spawn anything.

Python ≥ 3.12, official MCP Python SDK **`mcp>=2.3,<3`** (SDK 2.x — its API differs from 1.x;
check the installed SDK source when in doubt). Packaged with uv, `src/` layout.
Works on Windows, macOS and Linux.

This document is the design contract the code is written against: the module APIs, the
config format and the event log schema. The README is the user guide.

## Layout

```
mcp-switchboard/
  pyproject.toml
  DESIGN.md                           # this file
  README.md
  examples/config.toml
  src/mcp_switchboard/
    __init__.py                       # __version__
    __main__.py                       # calls cli.main
    config.py                         # config file, ServerSpec, ${VAR} expansion, secrets.env
    catalog.py                        # on-disk tool catalog + search
    upstream.py                       # lazy lifecycle of upstream servers
    gateway.py                        # the MCP server agents talk to (meta-tools)
    clients.py                        # install into / import from agent clients
    cli.py                            # `mcp-switchboard` command line
    events.py                         # v0.2: event log writer/reader, args_digest, redaction
    spool.py, usage.py, bench.py      # v0.3: large-result spool, usage ranking, token benchmark
    suggest.py, validation.py, buildinfo.py   # v0.4: did-you-mean ranking, argument checks, build id
    skills.py                         # v0.5: skills over MCP (generated, local, upstream)
  tests/
    conftest.py                       # shared fixtures (see below)
    fixtures/fake_server.py           # standard-library stdio MCP server used by the tests
    test_config.py, test_catalog.py, test_upstream.py, test_gateway.py,
    test_clients.py, test_cli.py, test_secrets_env.py
    test_events.py, test_monitoring.py  # v0.2
    test_v03_gateway.py, test_usage.py, test_bench.py  # v0.3
    test_v04_audit.py                 # v0.4
    test_skills.py                    # v0.5
```

## Config file (TOML)

Path resolution (first hit wins): `--config` CLI flag → `$MCP_SWITCHBOARD_CONFIG` →
`~/.mcp-switchboard/config.toml`. State dir: `$MCP_SWITCHBOARD_HOME` or
`~/.mcp-switchboard/` (holds `cache/catalog.json`, `logs/`, `backups/`).

```toml
[settings]
idle_timeout = 600          # seconds an upstream may sit idle before shutdown (0 = never)
startup_timeout = 60        # seconds for spawn + initialize + list_tools
call_timeout = 300          # seconds per tools/call
expose = "discovery"        # "discovery" | "activate"   (see Gateway)
max_running = 8             # LRU-evict idle upstreams beyond this many running

[servers.github]
description = "GitHub: repos, issues, pull requests, code search"   # REQUIRED-ish; drives routing
tags = ["git", "pr", "issues"]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]
env = { GITHUB_PERSONAL_ACCESS_TOKEN = "${GITHUB_TOKEN}" }
cwd = "/path/to/workdir"   # optional
idle_timeout = 300          # per-server overrides of settings.*
keep_alive = false          # true = never idle-stop once started
enabled = true
allow_tools = ["*"]         # fnmatch globs, applied before deny
deny_tools = ["delete_*"]

[servers.linear]
description = "Linear issue tracker"
url = "https://mcp.linear.app/mcp"          # transport inferred: url → "http"
transport = "http"                          # "stdio" | "http" | "sse" (optional, inferred)
headers = { Authorization = "Bearer ${LINEAR_API_KEY}" }

[profiles.codex]            # `mcp-switchboard serve --profile codex` sees only these
servers = ["github"]
```

`${VAR}` and `${VAR:-default}` are expanded from the environment in `command`, `args`,
`env`, `cwd`, `url`, `headers` **at connect time** (not at load time, so the cached
config never stores secrets). Missing var without default → connect error naming the var.
Server names: `^[A-Za-z0-9_-]{1,48}$`.

## Module contracts (internal API)

### config.py
```python
DEFAULT_HOME: Path                     # ~/.mcp-switchboard
def state_home() -> Path                # $MCP_SWITCHBOARD_HOME or ~/.mcp-switchboard (Path.home() resolved
                                       # per call, so a patched HOME/USERPROFILE is honoured)
def default_config_path() -> Path       # $MCP_SWITCHBOARD_CONFIG or state_home()/"config.toml"

class ConfigError(Exception): ...

@dataclass(frozen=True)
class ServerSpec:
    name: str
    description: str = ""
    tags: tuple[str, ...] = ()
    transport: Literal["stdio", "http", "sse"] = "stdio"
    command: str | None = None
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)   # stored as types.MappingProxyType / frozen
    cwd: str | None = None
    url: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    idle_timeout: float | None = None      # None → settings default
    startup_timeout: float | None = None
    call_timeout: float | None = None
    keep_alive: bool = False
    enabled: bool = True
    allow_tools: tuple[str, ...] = ("*",)
    deny_tools: tuple[str, ...] = ()
    def fingerprint(self) -> str           # sha256 hex of launch-relevant fields (transport, command,
                                           # args, env KEYS+raw values, cwd, url, header raw values) —
                                           # NOT description/tags/timeouts. Used for cache invalidation.
    def tool_allowed(self, tool_name: str) -> bool
    def resolved(self) -> "ServerSpec"     # copy with ${VAR} expanded; raises ConfigError on missing var

@dataclass(frozen=True)
class Settings:
    idle_timeout: float = 600
    startup_timeout: float = 60
    call_timeout: float = 300
    expose: Literal["discovery", "activate"] = "discovery"
    max_running: int = 8

@dataclass(frozen=True)
class Config:
    path: Path | None
    settings: Settings
    servers: Mapping[str, ServerSpec]          # insertion-ordered
    profiles: Mapping[str, tuple[str, ...]]
    def for_profile(self, profile: str | None) -> "Config"   # filters servers; unknown profile → ConfigError
    def enabled_servers(self) -> list[ServerSpec]
    def effective(self, spec: ServerSpec, field: str) -> float   # per-server override or settings value

def expand_env(value: str, env: Mapping[str, str] | None = None) -> str
def env_references(value: str) -> set[str]               # names of ${VAR} / ${VAR:-d} references
    # ServerSpec.env_references() -> set[str]: the same over all launch fields
def load_config(path: Path | None = None) -> Config     # missing file → empty Config (not an error)
def parse_config(data: dict, path: Path | None = None) -> Config   # validation, clear ConfigError msgs
def server_to_toml_table(spec: ServerSpec) -> dict      # minimal dict (omit defaults) for writing back
def save_server(path: Path, spec: ServerSpec, *, replace: bool = False) -> None
    # add/replace [servers.<name>] preserving the rest of the file & comments (use tomlkit);
    # existing name and not replace → ConfigError
def remove_server(path: Path, name: str) -> bool
```

### catalog.py
Persisted at `state_home()/cache/catalog.json`, written atomically (tmp file + os.replace).
Every mutation holds an OS file lock (`catalog.json.lock`: msvcrt / fcntl) across re-read,
change and save, so processes sharing the cache (gateways, CLI) never drop each other's
entries. A change that cannot be persisted is still kept in memory (the write raises OSError).
```python
@dataclass
class ToolEntry:
    server: str
    name: str
    description: str
    input_schema: dict
    output_schema: dict | None = None
    annotations: dict | None = None        # e.g. readOnlyHint
    title: str | None = None
    def summary(self, max_len: int = 160) -> str   # first sentence / line, truncated with "…"

@dataclass
class ServerCatalog:
    server: str
    fingerprint: str
    indexed_at: float                      # unix time of the last listing; 0 = never listed
                                           # under this fingerprint
    tools: list[ToolEntry]
    error: str | None = None               # last failed start, if any (informational)

class Catalog:
    def __init__(self, path: Path | None = None)   # default state_home()/cache/catalog.json
    def load(self) -> None
    def save(self) -> None
    def get(self, server: str) -> ServerCatalog | None
    def is_fresh(self, spec: ServerSpec) -> bool    # listed (indexed_at > 0) under the current fingerprint;
                                                    # a later failed start does NOT make it stale (start
                                                    # failures are often specific to one process/moment)
    def update(self, server: str, fingerprint: str, tools: list[ToolEntry]) -> None  # also saves; clears error
    def record_error(self, server: str, fingerprint: str, error: str) -> None
        # keeps tools + indexed_at when the fingerprint is unchanged, else tools=[] / indexed_at=0
    def drop(self, server: str) -> None
    def find_tool(self, server: str, tool: str) -> ToolEntry | None
    def search(self, query: str, servers: Sequence[ServerSpec], limit: int = 10) -> list[SearchHit]

@dataclass
class SearchHit:
    server: str
    tool: str | None          # None = server-level hit (server not indexed yet, matched on description/tags)
    score: float
    summary: str
```
Search: case-insensitive tokenization (split camelCase, snake_case, kebab, punctuation),
light stemming (strip plural "s"/"es"/"ing"/"ed" suffixes), BM25-style scoring over
tool name (weight 3), tool title+description (1), parameter names (1), server name+tags (2),
server description (1). Each query word counts once: its best match among itself and its
synonyms (synonyms weighted 0.6), so several synonyms never outrank the word itself.
Exact tool-name match gets a strong boost. Only servers passed in
`servers` are searched and tools filtered by `spec.tool_allowed`. Servers without a fresh
catalog produce server-level hits when their name/description/tags match. Deterministic order
(score desc, then server, tool).

### upstream.py
```python
class UpstreamError(Exception): ...      # message is user/LLM-facing: clear and actionable

class UpstreamManager:
    def __init__(self, config: Config, catalog: Catalog, *, log_dir: Path | None = None,
                 on_tools_changed: Callable[[str], Awaitable[None]] | None = None): ...
    async def __aenter__(self) -> "UpstreamManager"    # starts idle reaper task; spawns keep_alive? NO — keep_alive only
    async def __aexit__(self, *exc) -> None            # means "never idle-stop once started"; stop all
    def status(self, server: str) -> Literal["stopped", "starting", "running", "failed"]
        # "failed" only while the last START failed; a crashed session is "stopped" (restarts on use)
    async def ensure_started(self, server: str) -> None          # lazy connect; concurrent callers share one start
    async def list_tools(self, server: str, *, refresh: bool = False) -> list[ToolEntry]
        # returns cached catalog when fresh and not refresh; otherwise starts the server,
        # pages through tools/list, filters by allow/deny, updates the Catalog, returns entries
    async def call_tool(self, server: str, tool: str, arguments: dict | None) -> mcp.types.CallToolResult
        # starts if needed, enforces allow/deny (denied → UpstreamError), call_timeout,
        # updates last-used time; if the session died, restart once and retry ONLY if the
        # failure happened before the request was sent
    async def stop(self, server: str) -> None
    async def stop_all(self) -> None
    def running(self) -> list[str]
    def last_error(self, server: str) -> str | None   # why the last start failed / session died;
                                                      # cleared when a connection becomes ready
```
Requirements:
- Unknown / disabled server → `UpstreamError` listing valid names.
- Each connection lives in its own supervisor task inside an anyio TaskGroup owned by the
  manager (anyio cancel scopes / context managers must be entered and exited in the same
  task). Requests from other tasks use the shared `ClientSession` (concurrent calls OK).
- stdio: `mcp.client.stdio.stdio_client` + `StdioServerParameters`; child stderr goes to
  `log_dir/<server>.log` (NEVER to the gateway's stdout; the gateway speaks MCP over stdout).
  Must work on Windows for `npx`, `uvx`, `.cmd` shims (SDK 2.x resolves them via
  `shutil.which`). Environment: inherit `os.environ`, overlay spec.env.
- Stopping a stdio server stops its whole process tree. Windows: the SDK puts each child in a Job
  Object. POSIX: the gateway starts each stdio upstream as the leader of a new session
  (`start_new_session=True`, so its pid is its process-group id) and, once the transport has
  closed, sends SIGTERM to that group and SIGKILL after 2 s to what is left. This also runs when
  the server exited cleanly after its stdin closed (the SDK alone kills the group only when the
  server outlives its grace period, so a server's own children would otherwise survive). Only
  groups the gateway created are signalled, never the gateway's own.
- http: `mcp.client.streamable_http.streamable_http_client` with headers; sse: `mcp.client.sse`.
  The read timeout is `max(300, call_timeout + 30, idle_timeout + 30)` so long calls and idle
  SSE streams are not cut off; streamable HTTP has no SSE event size cap (results such as
  screenshots can exceed 1 MiB; the call timeout bounds them). HTTP 401/403 responses are
  recorded and turned into an actionable "needs authentication" hint (OAuth is not supported).
- Results are passed through unvalidated: the client session does not check structuredContent
  against the upstream's outputSchema (that is the consumer's call).
- An MCPError counts as a lost connection only when the transport really closed (`-32000` is
  also an ordinary JSON-RPC server error code); otherwise the upstream's message is reported.
- A request parked while its connection was stopped (idle reaper, max_running eviction)
  relaunches the server once instead of failing; re-listing tools counts as in-flight work.
- Catalog writes run on a worker thread and never fail a lifecycle path: errors are logged,
  waiters are always released, and the manager's task group never sees them.
- Idle reaper: every ~min(15s, idle/4) stop servers idle longer than their idle_timeout,
  skipping keep_alive and servers with in-flight calls. `max_running`: when starting a new
  one beyond the cap, stop the least-recently-used idle one first.
- When a connected upstream sends `notifications/tools/list_changed`, refresh its catalog and
  await `on_tools_changed(server)`.
- A failed start records the error in the catalog (`record_error`) and raises UpstreamError
  including the last ~20 lines of that server's stderr log.
- Every `UpstreamError` message is LLM-facing; callers (gateway, CLI) surface it verbatim.
- The catalog stores only tools allowed by allow/deny (these are not part of the fingerprint,
  so loosening them needs `list_tools(refresh=True)` / `index --force`).
- `keep_alive` servers are never evicted for `max_running`; if nothing is evictable the cap is
  exceeded temporarily (logged).

### tests/conftest.py + tests/fixtures/fake_server.py
`fake_server.py`: a runnable stdio MCP server — implemented with the standard library only
(newline-delimited JSON-RPC, handshake-era protocol) because importing the SDK costs seconds per
spawn on Windows; the SDK client in the tests validates every response —
started as `python tests/fixtures/fake_server.py [--name NAME] [--tools echo,add,slow,crash]
[--startup-delay SECS] [--fail-start] [--marker-file PATH]`. Tools: `echo(text)`, `add(a,b)`,
`slow(seconds)`, `crash()` (exits the process), `bump_tools()` (adds a tool + sends
tools/list_changed); opt-in via `--tools`: `fail(message)` (JSON-RPC error -32000) and `sloppy()`
(structuredContent that violates its outputSchema). On start it appends `<name> <pid> <time>` to `--marker-file` (so tests can
prove it was or was not spawned, and check the process is gone). Extra flags: `--page-size N`
(tools/list paging), `--grandchild-file PATH` (spawns a heartbeat grandchild to prove tree kill). Fixtures in conftest.py:
- `fake_server_cmd(name="fake", **opts) -> tuple[str, list[str]]` (sys.executable + args)
- `tmp_home` — **autouse**: points `HOME`, `USERPROFILE`, `CODEX_HOME`, `MCP_SWITCHBOARD_HOME` at a
  fresh tmp home (clears `MCP_SWITCHBOARD_CONFIG`) and returns the `MCP_SWITCHBOARD_HOME` path
- `make_config(tmp_path, servers: dict, settings: dict | None) -> Config` (writes
  `tmp_path/config.toml`, so `Config.path` is set)
- `anyio_backend` = `"asyncio"`

### gateway.py
```python
class Gateway:                          # the handlers; build_server is a thin wrapper around it
    def __init__(self, config: Config, manager: UpstreamManager, catalog: Catalog)
    server: mcp.server.lowlevel.Server
    async def upstream_tools_changed(self, server: str) -> None   # wire to UpstreamManager.on_tools_changed
def build_server(config: Config, manager: UpstreamManager, catalog: Catalog) -> mcp.server.lowlevel.Server
async def serve_stdio(config: Config, *, profile: str | None = None) -> None   # wires everything, runs until stdin closes
def build_instructions(config: Config, catalog: Catalog) -> str
```
Server name `"switchboard"`. **Instructions** (sent at initialize; most clients put them in
the system prompt) contain a compact directory: one line per enabled server —
`- <name>: <description> [tags] (N tools)` — plus 3–4 lines on how to use the meta-tools.
Keep under ~2.5k chars; truncate descriptions if many servers.

Meta-tools (discovery mode). Tool descriptions must be short but make the workflow obvious:
1. `list_servers()` → per server: name, description, tags, status (stopped/running/failed),
   tool_count (from cache or null), `last_error` (from this process or the shared catalog; only
   when not running).
2. `search_tools(query: str, server?: str, limit?: int = 8)` → hits: server, tool, summary.
   If no fresh catalog exists for a server that matched on description, say to call
   `describe_tools` on it (that indexes it).
3. `describe_tools(server: str, tools?: list[str])` → if `tools` omitted: every tool's name +
   summary (indexes the server lazily if needed). If given: full inputSchema (+outputSchema,
   annotations) for those tools; unknown names → error with closest-match suggestions (difflib).
4. `call_tool(server: str, tool: str, arguments?: object)` → proxy; return the upstream's
   CallToolResult content blocks / structuredContent / isError **unchanged**. Upstream/start
   errors → `isError: true` text result (never crash the gateway). Unknown tool → isError with
   suggestions. Validation of arguments is left to the upstream. Tool arguments given flat next
   to server/tool (no `arguments`) are used as the arguments; flat keys plus `arguments` → isError.

All meta-tool results are compact JSON text (one TextContent) except call_tool.
Meta-tools carry `annotations` (list/search/describe: readOnlyHint true; call_tool: none).
The search_tools description also carries a short directory (`name (description…)`, ~700 chars),
for clients that drop the initialize instructions.

**activate mode** (`settings.expose = "activate"`): additionally `activate_server(server)` and
`deactivate_server(server)`. Activated servers' tools are listed natively as
`<server>__<tool>` (with their real schemas, description prefixed `[<server>]`), calls are
routed by the name of the listed tool (names that would collide — e.g. server `a` + tool `b__c`
vs. server `a__b` + tool `c`, or a meta-tool name — are listed once, first wins), else by the
longest configured server name followed by `__`; the gateway sends `notifications/tools/list_changed`
when the set changes (and when an activated upstream's tools change). Gateway capabilities must
advertise `tools.listChanged = true` (only in activate mode; discovery mode's list never changes).
On the 2026-07-28 protocol the SDK drops plain list_changed notifications, so activate mode also
serves `subscriptions/listen` and publishes the change there. `<server>__<tool>` names are routed
in discovery mode too (only listed in activate mode). `call_tool` checks the tool name against the
server's catalog (re-listing a live server once if a cached catalog lacks it) and accepts
`arguments` given as a JSON-encoded object string. Error results are plain text with isError.

stdout hygiene: nothing but MCP frames on stdout. Logging → `state_home()/logs/gateway.log`.
`serve_stdio` applies the profile, owns the `UpstreamManager`, and shuts down (stopping every
upstream) on stdin EOF, SIGINT/SIGTERM (POSIX), Ctrl+C, or when its parent process exits.

### clients.py — register the gateway with agent clients; import existing servers
```python
CLIENTS = ("claude", "codex", "cursor", "gemini", "vscode", "t3")   # t3: print instructions only
@dataclass
class ClientTarget:
    client: str
    path: Path                 # config file it edits
    scope: str                 # "user" | "project"
def client_target(client: str, *, scope: str = "user", project_dir: Path | None = None) -> ClientTarget
class ClientError(Exception): ...      # unsupported client/scope, unparsable client file
def detected_clients(*, scope="user", project_dir=None) -> list[str]   # used by `install all`
def is_gateway_spec(spec: ServerSpec) -> bool
def gateway_launch(profile: str | None = None, *, config_path: Path | None = None) -> tuple[str, list[str]]
    # command + args that start the gateway: prefer the installed `mcp-switchboard` exe (shutil.which,
    # ignored when it lives in this source checkout's venv), else `uv run --directory <root>
    # mcp-switchboard serve` for a source checkout, else `uvx --from <package source> ...`;
    # include `--profile` / `--config <abs path>` when given
def install(client: str, *, name: str = "switchboard", profile: str | None = None,
            scope: str = "user", project_dir: Path | None = None, dry_run: bool = False,
            config_path: Path | None = None) -> InstallResult
@dataclass InstallResult: client, action ("added"|"updated"|"unchanged"|"removed"|"absent"|"instructions"),
    path, entry, backup, dry_run, message
@dataclass ImportResult: client, source, config_path, imported: list[ServerSpec],
    skipped: dict[name, reason], removed: list[str], backup, dry_run
def uninstall(client: str, *, name: str = "switchboard", scope="user", project_dir=None, dry_run=False) -> InstallResult
def read_client_servers(client: str, *, scope="user", project_dir=None) -> dict[str, ServerSpec]
def read_client_entries(client: str, *, scope="user", project_dir=None) -> dict[str, ServerSpec | str]
    # every entry: its spec, or the reason it cannot be moved into the switchboard (doctor)
def claude_local_servers() -> dict[str, list[str]]       # projects[<path>].mcpServers, by project
def forwarded_env_vars(config: Config) -> list[str]      # ${VAR}s of the config (+ MCP_SWITCHBOARD_HOME)
def codex_unforwarded_vars(config: Config) -> dict[str, list[str]]   # codex gateway entry -> missing
def import_servers(client: str, config_path: Path, *, names: list[str] | None = None,
                   remove_from_client: bool = False, scope="user", project_dir=None,
                   dry_run: bool = False) -> ImportResult
```
Client config facts (verify against current docs/files where possible; never clobber):
- **claude** user scope: `~/.claude.json` top-level `"mcpServers"`; project scope: `<project>/.mcp.json`
  `"mcpServers"`. Entry: `{"type":"stdio","command":…,"args":[…],"env":{…}}` / `{"type":"http","url":…,"headers":{…}}`.
  `~/.claude.json` is a large file holding unrelated state: load → change only `mcpServers` →
  write atomically, preserving all other keys.
- **claude** honours `$CLAUDE_CONFIG_DIR/.claude.json` for user scope (as Claude Code does);
  "local" scope (`projects[<path>].mcpServers`, the default of `claude mcp add`) is not imported,
  but `doctor` and `import --from claude` list those servers with how to move them by hand.
- **codex**: `~/.codex/config.toml` (or `$CODEX_HOME/config.toml`), user scope only `[mcp_servers.<name>]` with
  `command`, `args`, `env` (table), `cwd`, `startup_timeout_sec`, `tool_timeout_sec`, or `url` +
  `http_headers`/`bearer_token_env_var` for streamable HTTP. Edited as text, one `[mcp_servers.<name>]`
  span at a time (a comment block above a table stays with that table; new entries are appended),
  falling back to tomlkit; every result is re-parsed and refused (ClientError) unless only the
  edited entry changed (e.g. dotted-key layouts). Set `tool_timeout_sec` for the gateway ≥
  max over enabled servers of (effective startup_timeout + call_timeout) + 30. Codex starts MCP servers with a fixed set of system variables
  only, so the gateway entry gets `env_vars` = `forwarded_env_vars(config)`; `doctor` and `import`
  warn when an installed entry does not forward a variable the config now references.
- **cursor**: `~/.cursor/mcp.json` / `<project>/.cursor/mcp.json` `"mcpServers"`.
- **gemini**: `~/.gemini/settings.json` / `<project>/.gemini/settings.json` `"mcpServers"`.
- **vscode**: `<project>/.vscode/mcp.json` `"servers"` (project scope only).
- Every write: back up the original to `state_home()/backups/<client>-<timestamp>-<file>` first;
  a symlinked file is written at its target (the link stays).
- JSON files are read as JSONC (comments, trailing commas); a file with comments is never
  rewritten (ClientError that spells out the change to make by hand).
- `install` merges into an existing gateway entry: managed keys (command, args, type, timeouts)
  are replaced, keys the user added are kept (`env` as is, `env_vars` only gains names). When
  `$MCP_SWITCHBOARD_CONFIG` is set and no `--config` is given, `--config <abs path>` is baked in.
- `import_servers` converts client entries → ServerSpec (description defaults to "" — CLI then
  warns that descriptions drive routing), saves to the switchboard config, and with
  `remove_from_client=True` removes them from the client so the client no longer loads them
  eagerly. Skips the gateway's own entry and entries already present (report them).
  Values are translated into switchboard syntax: the client's own references become `${VAR}`
  (claude `${VAR}`/`${VAR:-d}`, gemini `$VAR`/`${VAR}`, cursor/vscode `${env:VAR}`, codex
  `env_vars`/`bearer_token_env_var`/`env_http_headers`), editor variables are resolved
  (`${workspaceFolder}` = project dir for project scope, `${userHome}`, `${pathSeparator}`), and
  every other `$` is escaped as `$$` (codex never expands). Entries that cannot work behind the
  gateway are skipped with a reason and never removed: remote servers without static headers
  (client-managed OAuth), `headersHelper`/`oauth`/`auth`/`authProviderType`, `envFile`, and
  unresolvable references such as `${input:…}`.

### cli.py — `mcp-switchboard <cmd>` (argparse, no extra deps)
- `serve [--profile P] [--config PATH]` → `gateway.serve_stdio`
- `list [--json]` → servers, status from catalog (indexed? tool count, error)
- `index [SERVER ...] [--force]` → start each (or all enabled) server, cache tools, stop it; print summary
- `search QUERY [--server S] [--limit N]`
- `tools SERVER [TOOL ...]` → like describe_tools
- `call SERVER TOOL [--args JSON]` → run one call (spawns, calls, stops)
- `add NAME (--command CMD [--arg A]... | --url URL) [--description D] [--tag T]... [--env K=V]... [--header K=V]...`
- `remove NAME`
- `import --from CLIENT [--scope user|project] [--project-dir DIR] [--only NAME...] [--remove] [--dry-run]`
- `install CLIENT [--profile P] [--scope ...] [--name switchboard] [--dry-run]`  (`all` installs every detected client)
- `uninstall CLIENT ...`
- `doctor` → config parse ok, each server's command resolvable (`shutil.which`), env vars present,
  catalog freshness, which clients have the gateway installed and which still load servers directly
  (movable ones with the import command, the others with the reason they stay), Claude local-scope
  servers, and codex gateway entries that do not forward a needed variable.
- `init` → write a commented starter config if none exists.
- every subcommand accepts `--config`; `add` also has `--cwd`, `--transport`, `--replace`;
  install/uninstall/import accept `--project-dir`. `init` leaves an existing config untouched.
Exit codes: 0 ok, 1 runtime error, 2 usage/config error (ConfigError, ClientError, bad flags).
Errors to stderr, concise.

## Testing
`uv run pytest -q` must pass on Windows, macOS and Linux (CI runs all three). Tests must not touch the real `~`, `~/.claude.json`,
`~/.codex` — always tmp dirs via monkeypatch (`HOME`, `USERPROFILE`, `CODEX_HOME`,
`MCP_SWITCHBOARD_HOME`). The key behavioural tests:
- a configured fake server is **not** spawned by `serve` startup, `list_servers`, or `search_tools`
  on a cached catalog (marker file stays empty);
- it **is** spawned by `call_tool` / `describe_tools` on an unindexed server;
- it is stopped after `idle_timeout` (use tiny timeouts);
- a crashing upstream yields an isError result and the gateway keeps serving;
- end-to-end over real stdio: launch `python -m mcp_switchboard serve` as a subprocess with an
  MCP `ClientSession`, run list_tools → exactly the meta-tools; call_tool echo works.

---

## v0.2 — event log for monitoring & upstream fidelity

Two goals: (1) external monitoring tools (anything that reads agent session logs to report
which tools were used) must keep seeing *real* tool identities even though agents now call
`mcp__switchboard__call_tool`, and can gain gateway-only facts (cold starts, startup latency,
idle stops, upstream errors); (2) upstream servers with rich behaviour (Blender: long usage
instructions incl. "ask before paid render_cloud"; Colab: tools that only appear after a browser
tab connects, a 60 s blocking connect tool that sends progress, state lost on restart) must work
through the gateway.

### A. Event log for external monitoring tools — schema v1
Location: `state_home()/logs/events/<YYYY-MM-DD>/<gw>.jsonl` where `<gw>` = gateway session id
(uuid4 hex, one per `serve` process; date = UTC date the line was written — a process crossing
midnight opens a new file under the new date). The schema is a public contract: fields are only
ever added (readers must ignore unknown fields and tolerate missing optional ones); a breaking
change would bump `v`. One JSON object per line, UTF-8, `\n`, each line
written with a single `write()` + flush (no partial lines on crash beyond the last). Never
contains secrets (see redaction). Retention: on gateway start delete date dirs older than
`settings.event_retention_days` (default 30; 0 = keep forever). `settings.events = true|false`
(default true) disables the log entirely. CLI one-shot commands (`index`, `call`) also log, with
`client = {"name": "mcp-switchboard-cli"}`.

Common fields on every event:
`v` (=1), `ts` (UTC ISO-8601 with milliseconds and `Z`, e.g. `2026-12-16T17:21:04.123Z`),
`event`, `gw`, `pid`, `client` (`{"name","version"}` from the MCP initialize clientInfo, or null
before initialize), `profile` (str|null).

| event | extra fields |
|---|---|
| `gateway_start` | `version`, `config_path`, `servers` (list of names), `expose` |
| `gateway_stop` | `uptime_s`, `calls` |
| `upstream_start` | `server`, `transport`, `startup_ms`, `tool_count`, `reason` (`call`/`describe`/`search`/`index`/`activate`) |
| `upstream_start_failed` | `server`, `startup_ms`, `error` (≤500 chars) |
| `upstream_stop` | `server`, `reason` (`idle`/`evicted`/`shutdown`/`crash`/`manual`/`timeout`), `uptime_s`, `calls` |
| `tools_changed` | `server`, `tool_count`, `added` (names), `removed` (names) |
| `meta` | `tool` (list_servers/search_tools/describe_tools/activate_server/deactivate_server), `server` (or null), `query` (search only, ≤200 chars), `result_count`, `duration_ms`, `is_error` |
| `call` | `call_id` (uuid4 hex), `server`, `tool`, `mode` (`call_tool`/`native`), `args_digest`, `args_bytes`, `args_preview` (≤300 chars, redacted), `started` (ts the call began), `duration_ms` (incl. startup), `cold_start` (bool: this call started the upstream), `startup_ms` (int or null), `is_error`, `error_kind` (null/`upstream_error`/`start_failed`/`timeout`/`denied`/`unknown_tool`/`crash`/`rejected`/`bad_arguments`/`breaker_open`/`malformed_response`/`invalid_arguments` (v0.4)), `error` (≤500 chars or null), `result_bytes`, `content_types` (e.g. `["text","image"]`) |

**args_digest** (a reader that links agent logs to events must implement exactly this; the test
vectors below are checked by `tests/test_events.py`):
the *inner* tool arguments, normalized as: `arguments` if present (a JSON string is
`json.loads`-ed), else the flat extra keys (everything except `server`, `tool`), else `{}`;
then `sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()[:16]`.
Vectors: `{"code":"print(1)","b":[1,2.5,"ü"]}` → `bd1792350f6ac0b9`; `{}` → `44136fa355b3678a`; None → same as `{}`.
For native-mode calls the inner arguments are the call's arguments as-is.

**Redaction** for `args_preview`: values of any key matching
`(?i)(token|secret|passw|api[_-]?key|auth|cookie|credential|private)` → `"***"` (recursively);
strings longer than 120 chars truncated with `…`; whole preview ≤300 chars.
(Extended in the implementation, see the notes below; readers should never parse the preview.)

**Result `_meta`**: every proxied CallToolResult gets `_meta["io.mcp-switchboard/call"] =
{"call_id", "server", "tool", "duration_ms", "cold_start"}` merged into (never replacing) the
upstream's `_meta`. Gateway-originated error texts start with `switchboard: `.

### B. Upstream instructions passthrough
Catalog stores per server `instructions` (from InitializeResult, ≤6000 chars), `server_info`
(`{"name","version"}`), refreshed whenever the upstream initializes. CATALOG_VERSION bump.
- `describe_tools(server)` result includes `"instructions"` when present (both with and without
  `tools`), and counts as having delivered them for this gateway session.
- First successful `call_tool` (or native call) to a server in a gateway session whose
  instructions were not yet delivered: append one extra TextContent block
  `"[switchboard] Usage notes from <server> (shown once):\n<instructions>"` after the upstream's
  content. `settings.forward_instructions = true` (default) controls this.
- `build_instructions` / `list_servers`: mark servers that have notes (e.g. `(15 tools, has usage notes)`).

### C. Dynamic tool sets (Colab)
Per-server `dynamic_tools = false` (default). When true: after every call to that server the
gateway re-lists its tools (bounded: ≤5 s; failure ignored); `describe_tools`/`search_tools` on
a running dynamic server re-list first. Regardless of the flag: an unknown tool on a *running*
server triggers one re-list before an `unknown_tool` error (already partially there — keep).
When a call's server changed its tool set during/just after the call (via list_changed or the
re-list), append a TextContent `"[switchboard] <server> tools changed: +a, +b, -c. Use describe_tools(\"<server>\") to see them."`.

### D. Progress forwarding
If the client's `tools/call` carries `_meta.progressToken`, relay upstream
`notifications/progress` for that call to the client under the client's token (progress,
total, message). Check SDK 2.x ClientSession.call_tool for a progress callback parameter and the
server request context for sending progress.

### E. CLI
`mcp-switchboard events [--server S] [--since 1h|ISO] [--follow] [--json]` — human tail of the
event log (compact one line per event). `doctor` reports events dir + retention.

### F. Linking agent logs to gateway events (guidance for monitoring tools)
An agent's own session log records only the gateway's tools. To recover the real upstream call:
- **Unwrap** a tool call whose name is `mcp__<gateway>__call_tool` (Claude Code style; other
  clients join server and tool differently, e.g. `<gateway>__call_tool` or
  `mcp_<gateway>_call_tool`): the upstream is `arguments.server` / `arguments.tool`, the inner
  arguments are normalized as for `args_digest` (arguments may arrive as a JSON string).
  `mcp__<gateway>__<server>__<tool>` is a native (pinned/activated) call of that upstream tool
  with its arguments as-is. Meta-tools (`list_servers`, `search_tools`, `describe_tools`,
  `get_result`, `list_resources`, `read_resource`, `get_prompt`, `activate_server`,
  `deactivate_server`) are gateway bookkeeping, not upstream calls.
- **Match** each unwrapped call to the gateway's `call` event with the same `server`, `tool` and
  `args_digest`, nearest `started`/`ts` within ±120 s; a reasonable fallback is same server + tool,
  nearest within ±10 s (mark such links as fuzzy). Results also carry the `call_id` in
  `_meta["io.mcp-switchboard/call"]`, for clients that log result metadata.
- **Gateway lifetime**: a gateway that was hard-killed writes no `gateway_stop`; treat it as ended
  at its last event.

### v0.2 implementation notes (how the contract above was read)
- `events.py`: `EventLog(directory, *, profile, client)` (`EventLog.disabled()` is a no-op),
  `emit(event, **fields)` and `record_call(trace, ...)` never raise; a file is kept open per UTC
  date and each line is one unbuffered `write()`. `CallTrace` carries `call_id`/`started`;
  `call_tool_arguments(args)` normalizes call_tool requests for `args_digest`; `cleanup_events`
  (retention), `EventReader`/`format_event` (CLI). Writes are synchronous (a few microseconds per
  line to a local file), so ordering is exact and nothing is lost at exit.
- `UpstreamManager(..., events=EventLog)`: `list_tools(server, *, refresh, reason)`,
  `ensure_started(server, *, reason)`, `call_tool(..., *, progress_callback)`,
  `stop(server, *, reason="manual")`, `stop_all(*, reason="manual")` (`__aexit__` uses
  "shutdown"), `refresh_tools(server)` (bounded re-list of a running server; reports changes to
  `on_tools_changed`), `settle_tools(server)` (waits for list_changed refreshes in progress).
  `track_launches()` (context manager, per task) tells a caller which starts it triggered:
  `cold_start`/`startup_ms` of a call. `UpstreamError.kind` feeds `error_kind`.
- `tools_changed` is emitted whenever an indexing pass changes the cached tool set of a server
  under the same fingerprint (also at a start whose tool set differs from the cache, e.g. Colab
  after a restart); the first indexing of a server is not a change.
- Digest normalization (writers and readers): a JSON-string `arguments` is decoded *first*; then a null or
  blank-string value (also one decoded from `"null"` or `"\"\""`) counts as absent, so flat keys
  next to it are the inner arguments (what the gateway forwards); a JSON string that does not
  decode is digested as that string. Vectors: `{"server":"s","tool":"t","arguments":"null"}` →
  `44136fa355b3678a` (= `{}`); `{"server":"s","tool":"t","arguments":"null","a":1}` →
  `015abd7f5cc57a2d` (= `{"a":1}`).
- Redaction (extends A; readers never parse the preview): the key pattern also matches `passphrase`,
  `pwd`, `access_key`, `ssh_key`, `bearer`, `jwt`; in a mapping with `name`/`key`/`header` plus
  `value` (header and env lists), `value` is masked when the name looks like a secret; strings are
  scanned for secrets (a JSON or Python-repr member named like a secret, a `key=value` query
  parameter named like one, `Bearer …`, and `sk-`/`ghp_`/`github_pat_`/`xox?-`/`AKIA`/JWT token
  shapes). Arguments that are a bare string (`arguments` that is not valid JSON, or a JSON string
  of a string) are previewed only as `<unparsed arguments, N chars>`. The `error` of `call` events
  and of `upstream_start_failed` gets the same text masking, and a `call`'s `error` also has every
  string value (≥4 chars) that redaction masks in its arguments replaced by `***` (upstreams echo
  bad input in their errors). The auth hint for HTTP 401/403 names only the URL's origin.
- `meta.query` is present on every `meta` event (null except for search_tools);
  `meta.result_count` is servers / hits / tools / activated tools (0 for deactivate and errors).
- `call` events are also written for call_tool requests rejected before reaching an upstream
  (`bad_arguments`, `unknown_tool`, `denied`; `server`/`tool` null when missing). An unknown
  or disabled server is `unknown_tool`. A JSON-RPC error answer from the upstream is `rejected`;
  an `isError` result is `upstream_error` (its first text block is the `error`).
- `result_bytes` is the UTF-8 size of the upstream's result as JSON (before the gateway's
  additions); `args_bytes` the UTF-8 size of the canonical JSON used for the digest.
- The CLI client is `{"name": "mcp-switchboard-cli", "version": <version>}`.
- Usage notes are cached only from a fresh InitializeResult, cut to 6000 chars; catalogs of
  version 2 are still read (instructions unknown until the next start), saved as version 3.
- Usage notes are delivered once per gateway session (deviation from B's "both with and without
  `tools`"): after that, `describe_tools` answers `"instructions": "(shown earlier in this
  session; …)"` unless called with `notes=true`. The initialize instructions tell the agent to
  read a marked server's notes with `describe_tools(server)` before its first call, and
  `search_tools` adds a `hint` naming hit servers whose notes this session has not seen.
- Dynamic tool sets across sessions: the catalog records per server `base_tools` (the names listed
  by a start's own indexing pass; an optional field, catalog version unchanged). For a
  `dynamic_tools` server that is not running in this gateway, cached tools outside `base_tools`
  appeared at runtime in an earlier session: `search_tools` hits and `describe_tools` entries for
  them carry a `note` naming the setup tools. `list_servers` rows have `"dynamic_tools": true`,
  the directory says "tools change at runtime". A `call_tool` whose server is not running and
  whose tool came from the cache starts the server first and checks the tool against the fresh
  tool list before forwarding (`unknown_tool` otherwise, with the setup hint for dynamic
  servers); the tools-changed note of such a call compares against the cache from before the
  start. Concurrent sessions with different runtime states still share (and overwrite) one cache.
- Summaries (`search_tools`, `describe_tools(server)`) are the first sentence of the description;
  a hard-wrapped first line (≥40 chars, no sentence end) continues on the following lines up to a
  blank line or a list/section line.
- Progress is relayed only when the client's request carries `_meta.progressToken`; the upstream
  then gets its own token. Retention cleanup runs on every gateway start (also with events off).

---

## v0.3 — ideas adopted from other lazy gateways (mcphub, lazy-tool, mcpzip, Docker, mcp-lazy-proxy, Orca)

Ten features: the gateway runtime (gateway.py, upstream.py, events.py, new spool.py) and
search/config/CLI (config.py, catalog.py, cli.py, clients.py, new usage.py, new bench.py).

### Config additions
```toml
pin = ["blender__get_scene_info", "github"]   # top-level; "server" = all its tools, "server__tool" = one tool
[settings]
result_budget_bytes = 32768   # call results whose content exceeds this are spooled (0 = never)
spool_ttl_hours = 24
detach_max = 8                # concurrent detached calls per gateway process
breaker_failures = 3          # consecutive failed STARTS before the server's breaker opens
breaker_cooldown = 30         # seconds the breaker stays open before a half-open retry
usage_boost = 0.5             # search ranking boost per log1p(call count)
usage_window_days = 30
[aliases]                     # search vocabulary: term -> expansion
k8s = "kubernetes"
nb = "notebook"
[profiles.codex]
servers = ["github"]
pin = ["github__create_pull_request"]   # optional; replaces top-level pin for this profile
```
`Settings` gains fields `result_budget_bytes:int=32768, spool_ttl_hours:float=24, detach_max:int=8,
breaker_failures:int=3, breaker_cooldown:float=30, usage_boost:float=0.5, usage_window_days:int=30`.
`Config` gains `pins: tuple[str, ...]` and `aliases: Mapping[str, str]`; `for_profile()` applies a
profile's `pin` if set and drops pins of servers outside the profile. Validation: a pin must name a
configured server (tool part unchecked at load; `doctor` warns when a pinned tool is not in the catalog).
`save_pins(path, pins)` writes the top-level `pin` list with tomlkit (comments preserved).

### 1. Pinned tools
Pinned tools are listed natively as `<server>__<tool>` (same naming/routing/description rules as
activate mode) in **both** expose modes, from the cached catalog only — pinning never spawns at
startup; a pinned tool with no cached entry is skipped (logged). Calling one spawns lazily as usual.
Pins resolve against the catalog at list time, so a catalog refresh updates them (send
list_changed only in activate mode, where listChanged is advertised; in discovery mode the pinned
set is computed once at initialize from the cache).
CLI: `mcp-switchboard pin list | add SPEC... | remove SPEC... | top N [--since 30d] [--replace]`;
`top` picks the N most-called (server, tool) pairs from the event log (usage.py) and adds them.

### 2. Spool oversized results + 3. Detached calls — one `get_result` meta-tool
- After a call (attached or detached) completes, if the serialized content exceeds
  `result_budget_bytes`, the full CallToolResult is spooled to `state_home()/spool/<call_id>.json`
  (expired files purged on gateway start and hourly; TTL `spool_ttl_hours`). The agent receives
  instead: isError as upstream, `_meta` as usual (+ `"spooled": true`), and one TextContent:
  `[switchboard] Result too large (N bytes, P pages): call get_result(call_id="…", page=1..P).`
  followed by a preview (first ≤2 KB of text content). structuredContent is spooled, not inlined -
  except for a native (pinned/activated) call of a tool listed with an object `outputSchema`:
  there structuredContent always stays inline (SDK clients reject a result without it), only the
  unstructured content is measured against the budget, and only it is spooled.
  Paging (computed once, at spool time, on a worker thread): text content is split into ≤8 KB
  pages on line boundaries where possible (linear: encode once, walk byte offsets, cut back to a
  UTF-8 lead byte); each image / audio / embedded-resource block is its own page, unless larger
  than the budget - then its page is a text describing it (type, mimeType, size, uri), and an
  embedded *text* resource is paged as text. structuredContent follows as JSON text on pages of
  its own (skipped when a text block already is exactly that JSON). Spool file v2: a JSON header
  line with page offsets, then one JSON line per page; `get_result` seeks to one page. Error
  results are scrubbed (`events.scrub_text` + the call's `secret_values`) before they are written.
- `call_tool(..., detach: true)` returns immediately `{"call_id","status":"accepted"}` (JSON text);
  the call runs in the gateway's task group (≤ `detach_max` concurrent, else isError
  `switchboard: too many detached calls`). Results of detached calls live in memory until fetched
  (an unspooled result is dropped after delivery; the status stays) or TTL, and are spooled if
  large; a timer sweeps finished jobs and at most 4 × `detach_max` finished jobs are kept (oldest
  dropped). Detached calls are NOT bounded by the client's request timeout but
  are still bounded by call_timeout.
- `get_result(call_id, page?: int = 1)` → status `pending` (with elapsed_s) / `done` / `failed` /
  `unknown` (unknown id, expired, or other gateway process); for done/failed returns the page's
  content blocks (with a final text line `[switchboard] page p/P` when P>1).
- Events: `call` gains `detached` (bool), `spooled` (bool), `result_pages` (int); new event
  `result_fetch` {call_id, server, tool, page, status}.

### 4. One-step resolve
`search_tools(query, server?, limit?, with_schema?: bool=false)` → response
`{"confidence": "confident"|"ambiguous"|"no_match", "hits": [...]}`; every hit has `why` (list of
matched terms/fields, e.g. `["name:screenshot", "desc:page"]`). With `with_schema=true` the top hit
(confident) or the top ≤3 hits (ambiguous) carry `input_schema` and `required`.
catalog.py: `SearchHit.why: tuple[str, ...]`, `SearchHit.score_parts: dict[str, float]`
(for `--explain`), and `search_confidence(hits) -> str` (no_match: no hits; confident: top hit is a
tool hit and (only hit or score ≥ 1.5 × second's); else ambiguous).

### 5. Usage-learned ranking
`usage.py`: `usage_counts(window_days=30, *, events_dir=None) -> dict[tuple[str, str], int]` counting
successful `call` events per (server, tool), cached in-process keyed by the events dir's file
mtimes/sizes (cheap to call per search); `top_tools(n, window_days=30) -> list[tuple[str, str, int]]`.
`Catalog.search(query, servers, limit=10, *, usage=None, aliases=None, usage_boost=0.5)` —
usage multiplies a tool's score by `1 + min(usage_boost * log1p(count), 1)` — only for tools that
matched on their own name/description/params (never server-level-only matches; usage never makes
an unrelated tool appear). `SearchHit.base_score` is the pre-usage score and `search_confidence`
compares it (top vs. the best other hit), so usage never inflates confidence. Aliases expand
query terms before tokenizing; alias keys are normalized like the query (`-`, `_`, spaces,
camelCase → words) and multi-word keys match as phrases (longest key wins).

### 6. Circuit breaker
Per server: `breaker_failures` consecutive failed starts → breaker open for `breaker_cooldown`
seconds: calls/describes fail fast (isError, `error_kind: "breaker_open"`, message includes the last
start error and seconds until retry). After cooldown one start attempt is allowed (half-open);
success closes it, failure re-opens. Failures inside a running server's tools don't count.
`list_servers` shows `breaker: "open"` + `retry_in_s`. Events `breaker_open` {server, failures,
cooldown_s, error} / `breaker_close` {server}.

### 7. Elicitation relay
If the downstream client advertised the elicitation capability **and its connection can carry
server→client requests** (not on the 2026-07-28 protocol, which has no back-channel; on handshake
protocols `ServerSession.can_send_request`), upstream sessions advertise it too and
`elicitation/create` requests from an upstream during a call are forwarded to the client (SDK
2.x server-side elicit API), and the answer returned upstream. Otherwise upstreams don't advertise
it. A relay is bounded by the remaining `call_timeout` of the originating call and cancelled when
that call ends; the upstream then gets `action: "cancel"` (event action `cancel`). Event `elicitation` {server, tool, action: accept|decline|cancel|unsupported}. Sampling is out of scope.

### 8. Resources & prompts
Catalog stores per server `resources` (uri, name, description, mimeType), `resource_templates`
(uriTemplate, name, description) and `prompts` (name, description, arguments) when the upstream
advertises those capabilities (listed during indexing, paged). New meta-tools:
`list_resources(server)` → resources + templates + prompts (from cache; indexes lazily like
describe_tools); `read_resource(server, uri)` → the upstream ReadResourceResult contents (spooled if
over budget); `get_prompt(server, prompt, arguments?)` → upstream GetPromptResult messages as JSON
text. describe_tools(server) reports `resource_count` / `prompt_count`. Directory/list_servers note
"has resources/prompts". Events: `meta` with tool names list_resources/read_resource/get_prompt.
Final meta-tool set (discovery): list_servers, search_tools, describe_tools, call_tool, get_result,
list_resources, read_resource, get_prompt (+ activate/deactivate in activate mode) + pinned tools.

### 9. Aliases + explanations
`[aliases]` config (above); `mcp-switchboard search QUERY --explain` prints score_parts and why.

### 10. Benchmark
`bench.py`: `estimate_tokens(config, catalog) -> {"eager": int, "lazy": int, "pinned": int,
"per_server": {name: int}}` — token estimate = ceil(len(compact JSON)/4) of what a client would load:
eager = every enabled server's tools/list as MCP Tool objects + its upstream instructions (clients
load both up front when servers are registered directly); lazy = the gateway's own tools/list
(meta-tools + pinned) + its instructions. Servers without a fresh catalog count 0 in eager. CLI `mcp-switchboard bench [--live] [--json]`: prints the
table; `--live` also spawns each server once to measure cold start (ms) and list latency.
The `gateway_start` event gains `schema_tokens: {"eager", "lazy", "unindexed"}` from estimate_tokens;
`unindexed` (int) = number of enabled servers without a fresh catalog — their eager cost is
unknown, so `eager − lazy` understates (and can even be negative) while it is non-zero; readers
should treat such sessions accordingly.

### Event log additions (v0.3)
New, all optional for readers: `call.detached`, `call.spooled`, `call.result_pages`; events
`result_fetch`, `breaker_open`, `breaker_close`, `elicitation`; `gateway_start.schema_tokens`.
`get_result` and the resource/prompt tools are meta-tools (`meta` events), never upstream calls;
pinned tools appear in agent logs under their native names (`mcp__switchboard__<server>__<tool>`).
The context a gateway session saved is `schema_tokens.eager − schema_tokens.lazy` (only meaningful
while `unindexed` is 0).

---

## v0.4 — usage audit

An audit of 813 real tool calls (one week, three agent apps, four upstream servers on two
machines) found six problems; each change below is additive to the v0.1–v0.3 contracts (event schema stays v1).

### 1. describe_tools without outputSchema
`describe_tools(server, tools=[...], with_output_schema?: bool = false)`: a tool's `outputSchema` is
returned only with `with_output_schema=true`; otherwise the detail carries `"has_output_schema": true`.
(One server's `get_job` was ~19,000 chars, mostly a ~4,400-token outputSchema.)
`search_tools(..., with_schema=true, with_output_schema?: bool = false)` adds `output_schema` to the
schema hits only on request. Natively listed tools (pins, activate mode) keep `outputSchema`: SDK
clients validate `structuredContent` against it, and the spool keeps such structuredContent inline.
`bench.estimate_tokens` gains `describe` (Σ over servers of the describe_tools detail of every
allowed tool, as returned now), `describe_per_server` and `output_schema` (the outputSchema tokens
describe_tools no longer returns by default); `eager` and `lazy` are unchanged (eager = what a client
loads natively, outputSchema included; lazy = meta-tools + pinned tools with outputSchema +
instructions). `gateway_start.schema_tokens` gains `describe` and `output_schema`.

### 2. Config hot-reload
`Gateway(..., watch_config: bool = False, profile: str | None = None)`; `serve_stdio` enables it.
Before every `tools/list` and `tools/call` the gateway compares `(mtime_ns, size)` of `config.path`
with the last one read (one `stat`); on a change it loads the file on a worker thread, applies the
profile and switches over:
- `UpstreamManager.apply_config(config) -> list[str]` (servers whose running upstream it stopped):
  new servers become startable; removed or disabled servers are dropped first (no new call can start
  them) and their running upstream is stopped; a server whose *launch key* changed (fingerprint +
  allow_tools + deny_tools) is stopped and starts with the new spec on next use (its breaker and
  last error are reset); other spec changes (description, tags, timeouts, keep_alive, the v0.4 keys)
  apply in place. The idle reaper re-reads timeouts on every pass. New StopReason `config`.
- The gateway rebuilds its specs, meta-tool descriptions and spool settings, drops activated servers
  that are gone, re-resolves pins (also in discovery mode) and clears read-cache entries of
  removed/changed servers. It sends `tools/list_changed` only when the natively listed tools (names +
  schemas) changed — in discovery mode too, where `listChanged` is not advertised (clients that
  ignore it keep their list; the meta-tool descriptions are not a reason to announce).
- An invalid file (parse/validation error, a profile that disappeared, a missing/unreadable file)
  never breaks the running gateway: the previous config stays, a warning is logged, `list_servers`
  returns `config_error`, and an unknown-server error mentions it. The broken file is not re-parsed
  until it changes again.
- `settings.expose` cannot change at runtime (logged); the initialize instructions of the running
  session are not resent. `secrets.env` needs no reload: `ServerSpec.resolved()` reads it at every
  connect.
- Event `config_reload` {ok, added, removed, changed (names), settings_changed, stopped, tools_changed,
  error} — emitted for every applied change and every failed load (not for comment-only edits).

### 3. Argument pre-validation (`validation.py`)
`check_arguments(input_schema, arguments) -> list[str] | None` and
`invalid_arguments_message(server, tool, problems, schema)`. `Gateway._prepare_call(server, tool,
arguments)` checks a call's arguments against the cached inputSchema before the upstream is started
or called; problems → `_ToolError(kind="invalid_arguments")`:
`switchboard: invalid arguments for jobs.get_history: missing required 'model_or_family'; unexpected
'model' (did you mean 'model_or_family'?). Expected:` followed by one line per top-level property
(`name: type (required)`; enums as `"a"|"b"|…` (≤5), arrays as `array of T`, objects with required
keys as `object {a, b}`, `anyOf`/`oneOf` as `T1|T2`; ≤20 lines; `(no other keys allowed)` when closed).
Rejected (and nothing else — never reject what the upstream might accept):
- a key of the top-level `required` that is absent;
- an unknown top-level key if the root has `additionalProperties: false` and no
  `$ref`/`oneOf`/`anyOf`/`allOf`/`not`/`if`/`patternProperties`/`unevaluatedProperties`/
  `dependentSchemas`/`propertyNames`, or if it is a close match (suggest.similarity ≥ 0.55) of a
  missing required key;
- a top-level value of a clearly wrong JSON type, judged by `jsonschema` (a transitive dependency of
  mcp, now declared) with a lax type checker: numbers/integers accept numbers, booleans and numeric
  strings; booleans accept 0/1 and true/false/yes/no/on/off strings; strings accept numbers;
  objects/arrays accept JSON-encoded strings of that shape; `null` always passes;
- a string outside a property's all-string `enum`.
Property schemas with composition/references are skipped, nested values are never checked, and any
schema the checker cannot handle (exception) disables the check for that call. Per-server
`validate_arguments = false` opts out. Dynamic-tools servers: the cached schema is trusted only when
the tool list is live (server running, just re-listed, or just started) or the tool is one of the
server's `base_tools`; otherwise the server is started first and the check runs against the fresh
list. error_kind `invalid_arguments` (the error text starts with `switchboard: invalid arguments`).

### 4. "Did you mean" (`suggest.py`)
`suggest(name, options, n=3) -> list[str]`, `did_you_mean(name, options) -> str`, `similarity(a, b)`:
names are split into stemmed words (catalog tokenizer: `_`/`-`/camelCase), each word matched against
the other name's words (exact 1, synonym 0.7, prefix ≥3 chars 0.6) both ways (Dice-style mean),
combined 0.6/0.4 with the difflib ratio of the whole names; a pure misspelling scores
`ratio − 0.15` when that is higher. Candidates below 0.35, or below 0.6 × the best score, are dropped.
Synonym groups (tool-name vocabulary): list/get/show/status/describe/info/fetch/read/view/inspect/query,
job/task/queue/work/run, stop/cancel/kill/abort/terminate/halt/end,
start/run/launch/begin/spawn/submit/exec/execute, create/add/new/make, delete/remove/rm/del/drop/
destroy/purge, update/edit/modify/set/change/patch, search/find/lookup/locate, wait/poll/watch/block,
capacity/resource/usage, server/service/host/node, file/document/doc, message/msg,
image/picture/img/photo, model/weights/checkpoint, log/logs/history.
Used for unknown tools (call_tool, describe_tools, native names) and unknown servers.

### 5. Read cache and polling hint
Per-server `read_cache_seconds: float = 0` (0 = off). For a tool whose cached annotations have
`readOnlyHint: true`, the key (server, tool, `args_digest(arguments)`) is looked up after the call
was validated; a hit younger than `read_cache_seconds` is returned instead of calling the upstream:
`_meta["io.mcp-switchboard/call"]` gains `cached: true` and `cache_age_s`, the `call` event has
`cached: true` (always present, false otherwise), and the post-call notes (usage notes, tools
changed) are skipped. Only successful results ≤ 256 KB are stored; at most 128 entries per gateway
process (LRU); entries of a removed/changed server are dropped on reload. The stored object is the
upstream result before spooling, so a big cached result is spooled again under the new call_id.
Polling hint (independent of the cache): per (server, tool, args digest) of read-only tools the
gateway keeps call times; the 5th call within 120 s gets one extra TextContent
`switchboard: tip: <server>.<tool> was called N times with the same arguments in 2 min;
<server>.<wait tool> (<summary>) can wait for a change instead of polling.` — only when the server's
allowed tools include one whose name contains `wait` (the most similar to the polled tool is named),
at most once per key and window. ≤512 keys tracked.

### 6. Observability
- Version 0.4.0. `buildinfo.build_id()` = first 12 hex of sha256 over the package's `*.py` files
  (relative path + bytes, sorted). `gateway_start` gains `build`; `mcp-switchboard --version` prints
  `mcp-switchboard 0.4.0 (build …)`; `doctor` prints `ok   version 0.4.0 (build …)`.
- `doctor` peers: dirs from `$MCP_SWITCHBOARD_PEER_EVENTS` (os.pathsep-separated) plus
  `settings.peer_event_dirs` (list of strings) are mirrored event dirs of other machines
  (`<dir>/<YYYY-MM-DD>/<gw>.jsonl`). For each, the newest `gateway_start` (scan: 3 newest date dirs,
  40 newest files each, first matching line per file) is reported; a different version or build is a
  `warn` line, an unreadable/empty dir too. Doctor's exit code is unaffected.
- `meta` events of `search_tools` gain `confidence` (`confident`/`ambiguous`/`no_match`) and `top`
  (`server.tool` of the best hit, `server` for a server-level hit, null without hits).
- `gateway_stop` gains `reason`: `eof` (stdin closed), `parent_exit`, `signal:<NAME>` (POSIX
  SIGINT/SIGTERM/SIGHUP), `cancelled` (cancelled from outside, e.g. Ctrl+C on Windows),
  `keyboard_interrupt`, `error`, and from the fallbacks `atexit`, `ctrl_break`, `console_close`,
  `logoff`, `shutdown` (Windows console control handler, which records and then lets the default
  termination proceed). `_StopRecorder.record` writes it once whichever path comes first. A hard
  kill (TerminateProcess, SIGKILL) cannot be caught — 61 of 408 gateways in the audit ended so:
  **readers should treat a gateway without `gateway_stop` as ended at its last event**.
- `format_event` (CLI `events`) shows `(cached)`, search confidence/top, the build, the stop reason
  and `config_reload` lines.

### Event log additions (v0.4)
Additive, all optional for readers: `call.cached` (bool), `call.error_kind = "invalid_arguments"`,
event `config_reload`, `gateway_start.build`, `gateway_start.schema_tokens.describe` /
`.output_schema`, `meta.confidence` / `meta.top` (search_tools), `gateway_stop.reason`.

---

## v0.5 — Skills over MCP (`io.modelcontextprotocol/skills`, SEP-2640)

`skills.py` builds a `SkillIndex` from local state only (config, catalog cache, `skill_dirs`), so
listing skills never starts an upstream. Every skill is built on its own: one that fails is logged and
left out, the others are served.

- **Negotiation.** The SDK's `server/discover` handler derives capabilities from
  `Server.get_capabilities(protocol_version=...)`; `_GatewayServer` overrides it so that only
  2026-07-28+ connections see `capabilities.extensions["io.modelcontextprotocol/skills"] = {}` and a
  plain `resources: {}` capability (no subscribe/listChanged). `skills/list` and `skills/get` are
  registered with `Server.add_request_handler`. On handshake-era connections, and with
  `serve_skills = false`, nothing is advertised and `skills/*` and `resources/*` answer `-32601`, as in
  0.4.0.
- **Synthesized skills** (`settings.generate_skills`, default false since 0.5.1; per server `skill = true`
  or `false` overrides it): `skill://switchboard/<name>/SKILL.md`. `<name>` = the server name if it is a valid skill name,
  else normalized to the Agent Skills rules, with `-2`, `-3` … when taken.
  Body: configured description, how to use `describe_tools` / `call_tool` / `get_result`, the cached
  usage notes (when `forward_instructions`), cached tool names with one-line summaries.
- **Local skills**: every sub-folder of a `settings.skill_dirs` entry (relative paths resolve against
  the config file's folder) that holds a `SKILL.md` whose frontmatter `name` equals the folder name,
  served verbatim as `skill://switchboard-local/<name>/<file>`, file names percent-encoded (hidden files
  and `__pycache__` skipped; > 512 files or > 16 MiB, bad frontmatter, a name mismatch: skipped and
  logged once). Frontmatter is parsed with PyYAML's safe loader restricted to YAML 1.2 scalars
  (`yes` and dates stay strings): hosts compare it field by field.
- **Upstream skills**: when an upstream declares the extension (in `extensions`, or `experimental`), a
  start pages through its `skills/list` after its tools were cached and stores the entries in the catalog
  (`skills` key; `[]` = none offered, absent = never listed). Upstream sessions still use the
  handshake (`initialize`); the request is sent on that session.
  - `check_upstream_entry` drops entries that break the spec (name, description, `_meta`, a manifest
    without its `SKILL.md`, files outside the skill's directory or with `..`, per-skill limits); at most
    500 entries / 2 MiB per upstream are kept.
  - The listing never costs the tools: it is bounded (3 s, at most half of the remaining
    `startup_timeout`). After a timeout the upstream is not asked again for 10 minutes; if the request
    killed the server, it is restarted and not asked again by this gateway.
  - Gateway URIs: `skill://<p>/<f>` → `skill://<server>/<p>/<f>`, `<scheme>://<rest>` →
    `skill://<server>/_<scheme>/<rest>`; frontmatter/digests/sizes unchanged;
    `_meta["dev.mcp-switchboard/upstream"] = server`. Nested skills share file URIs with the enclosing
    one. Upstreams named `switchboard` or `switchboard-local` do not get their skills served: those
    prefixes are the gateway's.
  - `resources/read` of a mapped URI (or any URI under a passed-through skill's root, for `"dynamic"`
    skills) starts the upstream (start reason `skill`). Returned content always gets a URI inside
    `skill://<server>/`, whatever the upstream claims.
  - Freshness: `skills/get` asks a running upstream and updates the cache with the answer (`-32602`
    drops the skill); a read whose bytes do not match the listed digest re-lists that upstream's skills
    before it returns; `skills/list` and `list_resources` re-list running upstreams in the background
    when their listing is older than the TTL.
- Results carry `resultType: "complete"`, `ttlMs: 60000`, `cacheScope: "private"`; `skills/list`
  pages by 50 (`cursor` = offset). Unknown skill or resource URIs → `-32602`.
- Clients without native skills: `list_servers` rows gain `skills` (count of cached upstream skills,
  only when non-zero), `list_resources(server)` gains `skills` (name, description, upstream URI), and
  `read_resource` accepts gateway skill URIs (server `switchboard` for synthesized/local ones).
- A 0.4.0 process that shares `catalog.json` drops the `skills` key when it saves; the skills are listed
  again on the server's next start.

### Launch fallback
`mcp-switchboard-gateway` is not registered on PyPI, so `gateway_launch` never writes the bare name: without
an installed executable or a source checkout it uses `uvx --from <local path it was installed from>`, else
`uvx --from git+https://github.com/Criptic/mcp-switchboard`.

### Event log additions (v0.5)
Additive: `upstream_start.reason = "skill"`; events `skills_list` {skill_count, total, page, sources
({synthesized, local, upstream} counts), upstreams, duration_ms}, `skill_get` {server, uri, source,
live, is_error}, `skill_read` {server, uri, source, via (`resources/read`/`read_resource`),
upstream_uri, cold_start, bytes, duration_ms, is_error, error}, `skills_indexed` {server,
skill_count, skills (names)} (when an upstream's cached skill entries changed).
