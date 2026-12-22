# Contributing

Thanks for your interest! Bug reports, fixes and focused features are welcome.

## Setup

```sh
git clone https://github.com/Criptic/mcp-switchboard
cd mcp-switchboard
uv sync                 # Python 3.12+, installs the dev dependencies
uv run pytest -q        # the whole suite; it must pass on Windows, macOS and Linux
```

The tests never touch your real home directory or client configs: every test runs against a
temporary `HOME` / `USERPROFILE` / `CODEX_HOME` / `MCP_SWITCHBOARD_HOME`, and upstream servers are
played by `tests/fixtures/fake_server.py` (standard library only).

## Guidelines

- Read [DESIGN.md](DESIGN.md) first: it is the contract for module APIs, the config format and the
  event log schema. Changes to any of these should update DESIGN.md (and README.md if users see
  them) in the same pull request.
- The event log schema (`v: 1`) is consumed by other tools: only add fields, never rename or
  remove them.
- Nothing but MCP frames may go to the gateway's stdout; log to `logs/gateway.log`.
- Add a test for every behaviour change, and keep the suite fast (tiny timeouts, the fake server).
- Keep dependencies minimal (no new runtime dependency without a strong reason).
- Add an entry to [CHANGELOG.md](CHANGELOG.md).

## Reporting bugs

Please include `mcp-switchboard --version`, your OS, the client (Claude Code, Codex, …), the output
of `mcp-switchboard doctor` and the relevant lines of `~/.mcp-switchboard/logs/` — with any tokens
or private paths removed. For security issues see [SECURITY.md](SECURITY.md).
