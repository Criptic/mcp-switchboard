"""Client registration / import round-trips on tmp files (conftest's tmp_home isolates ``~``)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_switchboard import clients
from mcp_switchboard.config import ServerSpec, load_config, save_server

GATEWAY_CMD = "C:/tools/mcp-switchboard.exe"


@pytest.fixture
def home(tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The tmp user home; the gateway launch command is pinned for deterministic entries."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    def fake_launch(profile: str | None = None, *, config_path: Path | None = None) -> tuple[str, list[str]]:
        return GATEWAY_CMD, ["serve", *(["--profile", profile] if profile else [])]

    monkeypatch.setattr(clients, "gateway_launch", fake_launch)
    return Path.home()


def backups(tmp_home: Path) -> list[Path]:
    folder = tmp_home / "backups"
    return sorted(folder.iterdir()) if folder.exists() else []


def write_json(path: Path, data: object, **dump: object) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, **dump)  # type: ignore[arg-type]
    path.write_text(text, encoding="utf-8", newline="")
    return text


# --------------------------------------------------------------------------- targets


def test_client_targets(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "proj"
    assert clients.client_target("claude").path == home / ".claude.json"
    assert (
        clients.client_target("claude", scope="project", project_dir=project).path
        == project.resolve() / ".mcp.json"
    )
    assert clients.client_target("codex").path == home / ".codex" / "config.toml"
    assert clients.client_target("cursor").path == home / ".cursor" / "mcp.json"
    assert clients.client_target("gemini", scope="project", project_dir=project).path == (
        project.resolve() / ".gemini" / "settings.json"
    )
    assert clients.client_target("vscode", scope="project", project_dir=project).path == (
        project.resolve() / ".vscode" / "mcp.json"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cc"))
    assert clients.client_target("claude").path == tmp_path / "cc" / ".claude.json"
    for client, scope in (
        ("vscode", "user"),
        ("codex", "project"),
        ("t3", "user"),
        ("nope", "user"),
        ("claude", "x"),
    ):
        with pytest.raises(clients.ClientError):
            clients.client_target(client, scope=scope)


def test_distribution_and_command_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The distribution is ``mcp-switchboard-gateway``; the command stays ``mcp-switchboard``. ``uvx`` gets
    the git source, never the bare name: it is not registered on PyPI, so anyone could take it."""
    assert (clients.DISTRIBUTION, clients.PACKAGE) == ("mcp-switchboard-gateway", "mcp-switchboard")
    if "site-packages" not in Path(clients.__file__).resolve().parts:  # running from a source checkout
        root = clients._source_root()
        assert root is not None and (root / "src" / "mcp_switchboard" / "clients.py").is_file()
    monkeypatch.setattr(clients.metadata, "distribution", _no_distribution)
    assert clients._package_source() == "git+https://github.com/Criptic/mcp-switchboard"
    from_index = SimpleNamespace(read_text=lambda name: None)  # installed without a direct URL
    monkeypatch.setattr(clients.metadata, "distribution", lambda name: from_index)
    assert clients._package_source() == clients.GIT_SOURCE


def _no_distribution(name: str) -> None:
    raise clients.metadata.PackageNotFoundError(name)


def test_gateway_launch_resolution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "src-checkout"
    installed = tmp_path / "bin" / "mcp-switchboard.exe"
    which: dict[str, str | None] = {"mcp-switchboard": str(installed), "uv": "/x/uv", "uvx": "/x/uvx"}
    monkeypatch.setattr(clients.shutil, "which", lambda name: which.get(name))
    monkeypatch.setattr(clients, "_source_root", lambda: root)

    command, args = clients.gateway_launch("work")
    assert command == str(installed.resolve()) and args == ["serve", "--profile", "work"]

    which["mcp-switchboard"] = str(root / ".venv" / "Scripts" / "mcp-switchboard.exe")  # dev venv
    assert clients.gateway_launch() == (
        "/x/uv",
        ["run", "--directory", str(root), "mcp-switchboard", "serve"],
    )

    which["mcp-switchboard"] = None
    monkeypatch.setattr(clients, "_source_root", lambda: None)
    monkeypatch.setattr(clients.metadata, "distribution", _no_distribution)
    command, args = clients.gateway_launch(config_path=tmp_path / "c.toml")
    assert command == "/x/uvx"
    assert args == [
        "--from",
        "git+https://github.com/Criptic/mcp-switchboard",  # the source ...
        "mcp-switchboard",  # ... provides the `mcp-switchboard` command
        "serve",
        "--config",
        str((tmp_path / "c.toml").resolve()),
    ]


def test_is_gateway_spec() -> None:
    assert clients.is_gateway_spec(ServerSpec("a", command="C:/bin/MCP-Switchboard.EXE", args=("serve",)))
    assert clients.is_gateway_spec(
        ServerSpec("a", command="uvx", args=("--from", "x", "mcp-switchboard", "serve"))
    )
    assert not clients.is_gateway_spec(ServerSpec("a", command="mcp-switchboard", args=("list",)))
    assert not clients.is_gateway_spec(ServerSpec("a", command="npx", args=("-y", "serve")))


# --------------------------------------------------------------------------- install / uninstall


def test_claude_install_preserves_unrelated_state(home: Path, tmp_home: Path) -> None:
    path = home / ".claude.json"
    original = {
        "numStartups": 42,
        "projects": {"C:/work": {"allowedTools": [], "mcpServers": {"local": {"command": "x"}}}},
        "mcpServers": {"github": {"type": "stdio", "command": "npx", "args": ["-y", "gh"], "env": {}}},
        "userID": "äöü-✓",
        "tipsHistory": {"a": 1.5, "b": None, "c": [True, False]},
    }
    original_text = write_json(
        path, original, indent=2, ensure_ascii=False
    )  # Claude writes no trailing newline

    result = clients.install("claude")
    assert result.action == "added" and result.path == path
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    assert not text.endswith("\n") and "äöü-✓" in text and '\n  "numStartups"' in text
    assert list(data) == list(original)  # key order kept
    assert {k: v for k, v in data.items() if k != "mcpServers"} == {
        k: v for k, v in original.items() if k != "mcpServers"
    }
    assert data["mcpServers"]["github"] == original["mcpServers"]["github"]
    assert data["mcpServers"]["switchboard"] == {
        "type": "stdio",
        "command": GATEWAY_CMD,
        "args": ["serve"],
        "env": {},
    }

    [backup] = backups(tmp_home)
    assert backup.name.startswith("claude-") and backup.name.endswith("-.claude.json")
    assert backup.read_text(encoding="utf-8") == original_text

    assert clients.install("claude").action == "unchanged"
    assert clients.install("claude", profile="p").action == "updated"
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["switchboard"]["args"] == [
        "serve",
        "--profile",
        "p",
    ]

    removed = clients.uninstall("claude")
    assert removed.action == "removed" and removed.backup is not None
    assert json.loads(path.read_text(encoding="utf-8")) == original
    assert clients.uninstall("claude").action == "absent"


def test_dry_run_writes_nothing(home: Path, tmp_home: Path) -> None:
    path = home / ".claude.json"
    text = write_json(path, {"mcpServers": {"switchboard": {"command": "old"}}})
    result = clients.install("claude", dry_run=True)
    assert result.action == "updated" and result.dry_run and result.entry is not None
    assert clients.uninstall("claude", dry_run=True).action == "removed"
    assert path.read_text(encoding="utf-8") == text
    assert backups(tmp_home) == []
    clients.install("cursor", dry_run=True)
    assert not (home / ".cursor").exists()


def test_codex_install_preserves_comments(home: Path, tmp_home: Path) -> None:
    path = home / ".codex" / "config.toml"
    path.parent.mkdir()
    original = (
        '# my codex settings\nmodel = "gpt-5"  # inline comment\n\n[profiles.fast]\nmodel = "o4-mini"\n'
    )
    path.write_text(original, encoding="utf-8")
    config_path = tmp_home / "config.toml"
    config_path.write_text("[settings]\nstartup_timeout = 20\ncall_timeout = 100\n", encoding="utf-8")

    assert clients.install("codex", config_path=config_path).action == "added"
    text = path.read_text(encoding="utf-8")
    assert text.startswith(original)
    assert "[mcp_servers.switchboard]" in text and "\n[mcp_servers]\n" not in text
    entry = tomllib.loads(text)["mcp_servers"]["switchboard"]
    assert entry == {
        "command": GATEWAY_CMD,
        "args": ["serve"],
        "startup_timeout_sec": clients.GATEWAY_STARTUP_TIMEOUT,
        "tool_timeout_sec": 150,
        "env_vars": ["MCP_SWITCHBOARD_HOME"],  # set by the test fixture; codex passes nothing else
    }
    assert clients.install("codex", config_path=config_path).action == "unchanged"
    assert len(backups(tmp_home)) == 1

    assert clients.uninstall("codex").action == "removed"
    after = path.read_text(encoding="utf-8")
    assert after.startswith(original) and "mcp_servers" not in after


def test_client_tool_timeouts_cover_per_server_overrides(home: Path, tmp_home: Path) -> None:
    """A slow server's own startup/call timeouts must not be cut short by the client."""
    config_path = tmp_home / "config.toml"
    config_path.write_text(
        "[settings]\nstartup_timeout = 20\ncall_timeout = 100\n\n"
        '[servers.colab]\ncommand = "uvx"\nstartup_timeout = 180\ncall_timeout = 300\n\n'
        '[servers.quick]\ncommand = "npx"\n\n'
        '[servers.off]\ncommand = "npx"\ncall_timeout = 9000\nenabled = false\n',
        encoding="utf-8",
    )
    codex = clients.install("codex", config_path=config_path).entry
    gemini = clients.install("gemini", config_path=config_path).entry
    assert codex is not None and codex["tool_timeout_sec"] == 180 + 300 + 30
    assert gemini is not None and gemini["timeout"] == (180 + 300 + 30) * 1000


@pytest.mark.parametrize(
    ("client", "rel", "key", "expected"),
    [
        ("cursor", ".cursor/mcp.json", "mcpServers", {"command": GATEWAY_CMD, "args": ["serve"]}),
        (
            "gemini",
            ".gemini/settings.json",
            "mcpServers",
            {"command": GATEWAY_CMD, "args": ["serve"], "timeout": 390_000},
        ),
        (
            "vscode",
            ".vscode/mcp.json",
            "servers",
            {"type": "stdio", "command": GATEWAY_CMD, "args": ["serve"]},
        ),
    ],
)
def test_json_clients_round_trip(
    home: Path, tmp_path: Path, client: str, rel: str, key: str, expected: dict[str, object]
) -> None:
    scope = "project" if client == "vscode" else "user"
    base = tmp_path if scope == "project" else home
    path = base / rel
    original = {"theme": "dark", key: {"other": {"command": "node", "args": ["x.js"]}}}
    write_json(path, original, indent=4)

    result = clients.install(client, scope=scope, project_dir=tmp_path)
    assert result.action == "added" and result.path == path.resolve()
    text = path.read_text(encoding="utf-8")
    assert '\n    "theme"' in text  # 4-space indentation kept
    data = json.loads(text)
    assert data["theme"] == "dark" and data[key]["other"] == original[key]["other"]
    assert data[key]["switchboard"] == expected

    clients.uninstall(client, scope=scope, project_dir=tmp_path)
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_install_creates_missing_file_without_backup(home: Path, tmp_home: Path, tmp_path: Path) -> None:
    result = clients.install("claude", scope="project", project_dir=tmp_path)
    assert result.action == "added" and result.backup is None
    assert (
        json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["switchboard"][
            "command"
        ]
        == GATEWAY_CMD
    )
    assert backups(tmp_home) == []


def test_crlf_line_endings_kept(home: Path) -> None:
    path = home / ".cursor" / "mcp.json"
    path.parent.mkdir()
    path.write_bytes(b'{\r\n  "mcpServers": {}\r\n}\r\n')
    clients.install("cursor")
    raw = path.read_bytes()
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")


def test_unparseable_client_file_is_not_touched(home: Path) -> None:
    path = home / ".cursor" / "mcp.json"
    path.parent.mkdir()
    path.write_text('{ "mcpServers": ', encoding="utf-8")
    with pytest.raises(clients.ClientError, match="cannot parse"):
        clients.install("cursor")
    assert path.read_text(encoding="utf-8") == '{ "mcpServers": '


def test_jsonc_files_are_read_but_not_rewritten(home: Path, tmp_home: Path) -> None:
    path = home / ".gemini" / "settings.json"
    path.parent.mkdir()
    text = (
        '{\n  // theme\n  "theme": "Default", /* block */\n'
        '  "mcpServers": {"pg": {"command": "uvx", "args": ["pg-mcp", "http://x//y"],},},\n}\n'
    )
    path.write_text(text, encoding="utf-8")
    assert clients.read_client_servers("gemini")["pg"].args == ("pg-mcp", "http://x//y")
    config_path = tmp_home / "config.toml"
    assert [s.name for s in clients.import_servers("gemini", config_path).imported] == ["pg"]
    with pytest.raises(clients.ClientError, match="contains comments.*switchboard"):
        clients.install("gemini")
    with pytest.raises(clients.ClientError, match='contains comments.*remove "pg"'):
        clients.import_servers("gemini", config_path, remove_from_client=True)
    assert path.read_text(encoding="utf-8") == text


def test_trailing_commas_alone_are_rewritten(home: Path) -> None:
    path = home / ".cursor" / "mcp.json"
    path.parent.mkdir()
    path.write_text('{"mcpServers": {"a": {"command": "x",},},}', encoding="utf-8")
    assert clients.install("cursor").action == "added"
    assert set(json.loads(path.read_text(encoding="utf-8"))["mcpServers"]) == {"a", "switchboard"}


CODEX_WITH_COMMENTS = """\
# my codex settings
model = "gpt-5"

[mcp_servers.switchboard]
command = "old"

# GitHub server -- keep this comment!
[mcp_servers.github]
command = "npx"
args = ["-y", "gh"]

[mcp_servers.github.env]
TOKEN = "abc"

# Linear (OAuth)
[mcp_servers.linear]
url = "https://mcp.linear.app/mcp"
bearer_token_env_var = "LINEAR_TOKEN"

# trailing section comment
[profiles.fast]
model = "o4-mini"
"""


def test_codex_edits_keep_comments_with_their_tables(home: Path, tmp_home: Path) -> None:
    path = home / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text(CODEX_WITH_COMMENTS, encoding="utf-8")

    assert clients.install("codex").action == "updated"
    text = path.read_text(encoding="utf-8")
    assert "# GitHub server -- keep this comment!\n[mcp_servers.github]\n" in text
    assert "# trailing section comment\n[profiles.fast]\n" in text
    assert tomllib.loads(text)["mcp_servers"]["switchboard"]["command"] == GATEWAY_CMD

    config_path = tmp_home / "config.toml"
    result = clients.import_servers("codex", config_path, remove_from_client=True)
    assert result.removed == ["github", "linear"]
    text = path.read_text(encoding="utf-8")
    assert "GitHub server" not in text and "Linear (OAuth)" not in text  # went with their tables
    assert "# trailing section comment\n[profiles.fast]\nmodel = \"o4-mini\"\n" in text
    assert text.startswith("# my codex settings\nmodel = \"gpt-5\"\n\n[mcp_servers.switchboard]\n")
    assert set(tomllib.loads(text)["mcp_servers"]) == {"switchboard"}

    assert clients.uninstall("codex").action == "removed"
    text = path.read_text(encoding="utf-8")
    assert "mcp_servers" not in text and "# trailing section comment\n[profiles.fast]" in text


def test_codex_dotted_keys_are_never_corrupted(home: Path) -> None:
    path = home / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        'model = "x"\nmcp_servers.github.command = "npx"\nmcp_servers.github.args = ["-y"]\n\n[tui]\nfoo = 1\n',
        encoding="utf-8",
    )
    clients.install("codex")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["mcp_servers"]["github"] == {"command": "npx", "args": ["-y"]}
    assert "mcp_servers" not in data["mcp_servers"]["switchboard"] and data["tui"] == {"foo": 1}


def test_reinstall_keeps_keys_the_user_added(home: Path, tmp_home: Path) -> None:
    path = home / ".codex" / "config.toml"
    clients.install("codex")
    text = path.read_text(encoding="utf-8").replace(
        'env_vars = ["MCP_SWITCHBOARD_HOME"]', 'env_vars = ["GITHUB_TOKEN"]\nenabled = true'
    )
    path.write_text(text, encoding="utf-8")
    assert clients.install("codex", profile="p").action == "updated"
    entry = tomllib.loads(path.read_text(encoding="utf-8"))["mcp_servers"]["switchboard"]
    assert entry["args"] == ["serve", "--profile", "p"] and entry["enabled"] is True
    assert entry["env_vars"] == ["GITHUB_TOKEN", "MCP_SWITCHBOARD_HOME"]

    claude = home / ".claude.json"
    write_json(claude, {"mcpServers": {"switchboard": {"command": "old", "env": {"DEBUG": "1"}}}})
    clients.install("claude")
    assert json.loads(claude.read_text(encoding="utf-8"))["mcpServers"]["switchboard"]["env"] == {"DEBUG": "1"}


def test_codex_gateway_forwards_the_variables_the_config_uses(
    home: Path, tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_home / "config.toml"
    save_server(config_path, ServerSpec("gh", command="npx", env={"T": "${GITHUB_TOKEN}"}))
    save_server(config_path, ServerSpec("lin", url="https://l/mcp", transport="http",
                                        headers={"Authorization": "Bearer ${LINEAR_KEY:-none}"}))
    clients.install("codex", config_path=config_path)
    entry = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))["mcp_servers"]
    assert entry["switchboard"]["env_vars"] == ["GITHUB_TOKEN", "LINEAR_KEY", "MCP_SWITCHBOARD_HOME"]
    assert clients.codex_unforwarded_vars(load_config(config_path)) == {}
    save_server(config_path, ServerSpec("pg", command="uvx", env={"P": "${PG_PASS}"}))
    assert clients.codex_unforwarded_vars(load_config(config_path)) == {"switchboard": ["PG_PASS"]}


def test_install_bakes_in_the_config_path_from_the_environment(
    home: Path, tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path | None] = []

    def launch(profile: str | None = None, *, config_path: Path | None = None) -> tuple[str, list[str]]:
        seen.append(config_path)
        return GATEWAY_CMD, ["serve"]

    monkeypatch.setattr(clients, "gateway_launch", launch)
    clients.install("cursor", dry_run=True)
    monkeypatch.setenv("MCP_SWITCHBOARD_CONFIG", str(tmp_home / "elsewhere.toml"))
    clients.install("cursor", dry_run=True)
    assert seen == [None, tmp_home / "elsewhere.toml"]


def test_symlinked_client_file_stays_a_link(home: Path, tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "mcp.json"
    write_json(real, {"mcpServers": {}})
    link = home / ".cursor" / "mcp.json"
    link.parent.mkdir()
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("cannot create symlinks on this machine")
    clients.install("cursor")
    assert link.is_symlink() and "switchboard" in json.loads(real.read_text(encoding="utf-8"))["mcpServers"]


def test_t3_prints_instructions(home: Path) -> None:
    result = clients.install("t3", profile="p")
    assert result.action == "instructions" and result.path is None
    assert GATEWAY_CMD in result.message and "--profile" in result.message
    assert clients.uninstall("t3").action == "instructions"
    with pytest.raises(clients.ClientError):
        clients.read_client_servers("t3")


def test_detected_clients(home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(clients.shutil, "which", lambda name: None)
    assert clients.detected_clients() == []
    (home / ".gemini").mkdir()
    (home / ".claude.json").write_text("{}", encoding="utf-8")
    assert clients.detected_clients() == ["claude", "gemini"]
    (tmp_path / ".vscode").mkdir()
    assert clients.detected_clients(scope="project", project_dir=tmp_path) == ["vscode"]


# --------------------------------------------------------------------------- import


def test_import_from_claude_with_remove(home: Path, tmp_home: Path) -> None:
    path = home / ".claude.json"
    write_json(
        path,
        {
            "oauthAccount": {"email": "x"},
            "mcpServers": {
                "github": {
                    "type": "stdio",
                    "command": "npx",
                    "args": ["-y", "gh"],
                    "env": {"TOKEN": "${GH_TOKEN}"},
                },
                "linear": {
                    "type": "http",
                    "url": "https://mcp.linear.app/mcp",
                    "headers": {"Authorization": "Bearer k"},
                },
                "events": {"type": "sse", "url": "https://e/sse", "headers": {"X-Key": "k"}},
                "notion": {"type": "http", "url": "https://mcp.notion.com/mcp"},
                "helper": {"type": "http", "url": "https://x/mcp", "headersHelper": "/bin/get-token.sh"},
                "my.server": {"command": "node", "args": ["s.js"]},
                "socket": {"type": "ws", "url": "ws://x"},
                "switchboard": {"type": "stdio", "command": GATEWAY_CMD, "args": ["serve"]},
            },
        },
        indent=2,
    )
    config_path = tmp_home / "config.toml"
    result = clients.import_servers("claude", config_path, remove_from_client=True)

    assert [s.name for s in result.imported] == ["github", "linear", "events", "my-server"]
    assert set(result.skipped) == {"socket", "switchboard", "notion", "helper"}
    assert "OAuth" in result.skipped["notion"] and "headersHelper" in result.skipped["helper"]
    assert result.removed == ["github", "linear", "events", "my.server"]
    assert result.backup is not None and result.backup.exists()

    servers = load_config(config_path).servers
    assert servers["github"].command == "npx" and dict(servers["github"].env) == {"TOKEN": "${GH_TOKEN}"}
    assert servers["linear"].transport == "http" and dict(servers["linear"].headers) == {
        "Authorization": "Bearer k"
    }
    assert servers["events"].transport == "sse"
    assert servers["my-server"].args == ("s.js",)
    assert all(s.description == "" for s in servers.values())

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["oauthAccount"] == {"email": "x"}
    assert set(data["mcpServers"]) == {"socket", "switchboard", "notion", "helper"}


def test_import_translates_dollar_syntax(home: Path, tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Values mean what they meant in the client: only the client's own references expand."""
    monkeypatch.setenv("HOME_PRICE", "7")
    monkeypatch.setenv("CLAUDE_TOKEN", "ct")
    codex = home / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex.write_text(
        '[mcp_servers.db]\ncommand = "dbserver"\nargs = ["--price", "${HOME_PRICE}"]\n'
        'env = { DB_PASSWORD = "pa$$word" }\nenv_vars = ["GITHUB_TOKEN"]\n',
        encoding="utf-8",
    )
    write_json(
        home / ".claude.json",
        {"mcpServers": {"cl": {"command": "x", "args": ["$5", "${CLAUDE_TOKEN}", "${MISSING:-d}"],
                               "env": {"P": "pa$$word"}}}},
    )
    config_path = tmp_home / "config.toml"
    clients.import_servers("codex", config_path)
    clients.import_servers("claude", config_path)
    servers = load_config(config_path).servers
    monkeypatch.setenv("GITHUB_TOKEN", "gh")
    db = servers["db"].resolved()
    assert db.args == ("--price", "${HOME_PRICE}")  # codex passes it literally
    assert dict(db.env) == {"DB_PASSWORD": "pa$$word", "GITHUB_TOKEN": "gh"}
    cl = servers["cl"].resolved()
    assert cl.args == ("$5", "ct", "d") and dict(cl.env) == {"P": "pa$$word"}


def test_import_resolves_or_refuses_editor_variables(home: Path, tmp_home: Path, tmp_path: Path) -> None:
    project = tmp_path / "proj"
    write_json(
        project / ".vscode" / "mcp.json",
        {
            "servers": {
                "fs": {"command": "npx", "args": ["fs-mcp", "${workspaceFolder}"], "env": {"T": "${env:TOK}"}},
                "api": {"command": "api", "env": {"KEY": "${input:api-key}"}},
                "envf": {"command": "e", "envFile": "${workspaceFolder}/.env"},
            }
        },
    )
    config_path = tmp_home / "config.toml"
    result = clients.import_servers(
        "vscode", config_path, scope="project", project_dir=project, remove_from_client=True
    )
    assert [s.name for s in result.imported] == ["fs"] and result.removed == ["fs"]
    assert "${input:api-key}" in result.skipped["api"] and "envFile" in result.skipped["envf"]
    fs = load_config(config_path).servers["fs"]
    assert fs.args == ("fs-mcp", str(project.resolve())) and dict(fs.env) == {"T": "${TOK}"}
    remaining = json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))["servers"]
    assert set(remaining) == {"api", "envf"}

    write_json(home / ".cursor" / "mcp.json", {"mcpServers": {"w": {"command": "x", "args": ["${workspaceFolder}"]}}})
    assert "only the editor can resolve" in clients.import_servers("cursor", config_path).skipped["w"]


def test_claude_local_scope_servers_are_reported(home: Path) -> None:
    write_json(
        home / ".claude.json",
        {
            "projects": {
                "C:/work/x": {"mcpServers": {"local1": {"command": "npx"}}},
                "C:/work/y": {"mcpServers": {"switchboard": {"command": GATEWAY_CMD, "args": ["serve"]}}},
                "C:/work/z": {"allowedTools": []},
            }
        },
    )
    assert clients.claude_local_servers() == {"C:/work/x": ["local1"]}


def test_import_from_codex(home: Path, tmp_home: Path) -> None:
    path = home / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text(
        "# keep me\n"
        'model = "gpt-5"\n\n'
        "[mcp_servers.gh]\n"
        'command = "npx"\n'
        'args = ["-y", "gh"]\n'
        "startup_timeout_sec = 20\n"
        "tool_timeout_sec = 90\n"
        'enabled_tools = ["search_*"]\n\n'
        "[mcp_servers.gh.env]\n"
        'TOKEN = "abc"\n\n'
        "[mcp_servers.lin]\n"
        'url = "https://mcp.linear.app/mcp"\n'
        'bearer_token_env_var = "LINEAR_KEY"\n'
        'http_headers = { "X-Team" = "core" }\n'
        'env_http_headers = { "X-Org" = "ORG_ID" }\n'
        "enabled = false\n\n"
        "[mcp_servers.oauth]\n"
        'url = "https://mcp.notion.com/mcp"\n',
        encoding="utf-8",
    )
    config_path = tmp_home / "config.toml"
    result = clients.import_servers("codex", config_path, remove_from_client=True)
    assert [s.name for s in result.imported] == ["gh", "lin"] and "OAuth" in result.skipped["oauth"]

    servers = load_config(config_path).servers
    gh, lin = servers["gh"], servers["lin"]
    assert gh.args == ("-y", "gh") and dict(gh.env) == {"TOKEN": "abc"}
    assert (gh.startup_timeout, gh.call_timeout, gh.allow_tools) == (20, 90, ("search_*",))
    assert lin.transport == "http" and not lin.enabled
    assert dict(lin.headers) == {
        "X-Team": "core",
        "X-Org": "${ORG_ID}",
        "Authorization": "Bearer ${LINEAR_KEY}",
    }

    after = path.read_text(encoding="utf-8")
    assert after.startswith('# keep me\nmodel = "gpt-5"\n')
    assert set(tomllib.loads(after)["mcp_servers"]) == {"oauth"}


def test_import_from_gemini_and_cursor_normalizes_vars(home: Path, tmp_home: Path) -> None:
    write_json(
        home / ".gemini" / "settings.json",
        {
            "mcpServers": {
                "pg": {
                    "command": "uvx",
                    "args": ["pg-mcp", "$DB_URL"],
                    "env": {"PASS": "${PG_PASS}"},
                    "cwd": "/srv",
                    "timeout": 45000,
                    "includeTools": ["query"],
                    "excludeTools": ["drop"],
                    "description": "Postgres",
                },
                "remote": {"httpUrl": "https://r/mcp", "headers": {"K": "$API_KEY"}},
                "legacy": {"url": "https://l/sse", "headers": {"K": "v"}},
                "oauth": {"httpUrl": "https://o/mcp", "authProviderType": "google_credentials"},
            }
        },
    )
    write_json(
        home / ".cursor" / "mcp.json",
        {"mcpServers": {"ctx": {"url": "https://c/mcp", "headers": {"A": "${env:TOK}"}}}},
    )
    config_path = tmp_home / "config.toml"
    assert "authProviderType" in clients.import_servers("gemini", config_path).skipped["oauth"]
    clients.import_servers("cursor", config_path)

    servers = load_config(config_path).servers
    pg = servers["pg"]
    assert pg.args == ("pg-mcp", "${DB_URL}") and dict(pg.env) == {"PASS": "${PG_PASS}"}
    assert (pg.cwd, pg.call_timeout, pg.allow_tools, pg.deny_tools, pg.description) == (
        "/srv",
        45.0,
        ("query",),
        ("drop",),
        "Postgres",
    )
    assert servers["remote"].transport == "http" and dict(servers["remote"].headers) == {"K": "${API_KEY}"}
    assert servers["legacy"].transport == "sse"
    assert servers["ctx"].transport == "http" and dict(servers["ctx"].headers) == {"A": "${TOK}"}


def test_import_skips_existing_and_conflicts(home: Path, tmp_home: Path) -> None:
    config_path = tmp_home / "config.toml"
    save_server(config_path, ServerSpec("same", description="kept", command="node", args=("a.js",)))
    save_server(config_path, ServerSpec("clash", command="python", args=("other.py",)))
    write_json(
        home / ".cursor" / "mcp.json",
        {
            "mcpServers": {
                "same": {"command": "node", "args": ["a.js"]},
                "clash": {"command": "node", "args": ["b.js"]},
                "fresh": {"command": "node", "args": ["c.js"]},
                "other": {"command": "node"},
                "broken": {"args": []},
            }
        },
    )
    result = clients.import_servers(
        "cursor", config_path, names=["same", "clash", "fresh", "broken", "ghost"], remove_from_client=True
    )
    assert [s.name for s in result.imported] == ["fresh"]
    assert result.skipped["same"] == "already in switchboard config"
    assert "different server" in result.skipped["clash"]
    assert result.skipped["broken"] == "no command or url"
    assert result.skipped["ghost"] == "not found in client config"
    assert result.removed == ["same", "fresh"]  # identical launch counts as imported; the clash stays

    remaining = json.loads((home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert set(remaining) == {"clash", "other", "broken"}
    servers = load_config(config_path).servers
    assert servers["same"].description == "kept" and servers["clash"].args == ("other.py",)


def test_import_dry_run_writes_nothing(home: Path, tmp_home: Path) -> None:
    path = home / ".claude.json"
    text = write_json(path, {"mcpServers": {"gh": {"command": "npx", "args": ["gh"]}}})
    config_path = tmp_home / "config.toml"
    result = clients.import_servers("claude", config_path, remove_from_client=True, dry_run=True)
    assert [s.name for s in result.imported] == ["gh"] and result.removed == ["gh"] and result.backup is None
    assert path.read_text(encoding="utf-8") == text
    assert not config_path.exists() and backups(tmp_home) == []


def test_read_client_servers(home: Path, tmp_path: Path) -> None:
    write_json(
        tmp_path / ".mcp.json",
        {
            "mcpServers": {
                "a": {"command": "x"},
                "bad": {},
                "switchboard": {"command": GATEWAY_CMD, "args": ["serve"]},
            }
        },
    )
    specs = clients.read_client_servers("claude", scope="project", project_dir=tmp_path)
    assert set(specs) == {"a", "switchboard"}
    assert clients.is_gateway_spec(specs["switchboard"])
    assert clients.read_client_servers("codex") == {}  # missing file → nothing
