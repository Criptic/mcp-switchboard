# Security policy

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Report them privately through
GitHub's [private vulnerability reporting](https://github.com/Criptic/mcp-switchboard/security/advisories/new)
(Security tab → "Report a vulnerability"). Include the version (`mcp-switchboard --version`), your
OS and steps to reproduce. You should get an answer within a few days; fixes are released as a new
patch version and noted in the changelog.

Only the latest release is supported with security fixes.

## Secrets and local data

mcp-switchboard runs locally with your user's permissions and starts the MCP servers you
configure. Things to know:

- **Keep secrets out of `config.toml`.** Reference them as `${VAR}`; they are expanded only when a
  server starts and are never written to the tool cache or the event log.
- **`~/.mcp-switchboard/secrets.env`** (`KEY=VALUE` lines) is a convenient place for tokens that
  should be in neither the config nor any agent app's settings. It is a plain-text file: make it
  readable only by you (`chmod 600 ~/.mcp-switchboard/secrets.env` on macOS/Linux), never commit
  it, and exclude it from backups/sync you do not trust. Variables in the process environment take
  precedence over it.
- **Event log** (`~/.mcp-switchboard/logs/events/`): results are never logged; arguments only as a
  short preview with secret-looking keys and token-shaped strings masked. Masking is best effort:
  disable the log with `events = false` if your tool arguments contain sensitive data that does
  not look like a secret.
- **Spooled results** (`~/.mcp-switchboard/spool/`): results larger than `result_budget_bytes`
  are stored unencrypted for `spool_ttl_hours`. Error results are scrubbed; ordinary results are
  stored as returned. Set `result_budget_bytes = 0` to never write results to disk.
- **Client configs**: `install`/`import` back up every file they change to
  `~/.mcp-switchboard/backups/`. Those backups contain whatever the original files contained
  (possibly tokens of servers you imported); delete them when you no longer need them.
- **Skills**: everything below a `skill_dirs` folder's skills (except hidden files) is readable by
  connected agents. Upstream servers' own skills are passed on under `skill://<server>/…`; their form is
  checked, their content is not. `serve_skills = false` turns skills off.
- **Approvals**: in discovery mode every upstream tool is reached through `call_tool`, so
  "always allow call_tool" in a client allows every upstream tool. Use `deny_tools`, pins or
  activate mode for per-tool approval (see the README).
