"""CLI argument parsing, exit codes and command behaviour via in-process ``main(argv)`` calls."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
import tomlkit

from mcp_switchboard import cli, clients
from mcp_switchboard.catalog import Catalog, ToolEntry
from mcp_switchboard.config import load_config

Run = Callable[..., tuple[int, str, str]]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Run:
    """``run("list", "--json") -> (exit code, stdout, stderr)``."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        clients,
        "gateway_launch",
        lambda profile=None, *, config_path=None: ("C:/bin/mcp-switchboard.exe", ["serve"]),
    )

    def invoke(*argv: str) -> tuple[int, str, str]:
        code = cli.main(list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return invoke


def write_config(tmp_home: Path, servers: dict[str, dict[str, object]]) -> Path:
    path = tmp_home / "config.toml"
    path.write_text(tomlkit.dumps({"servers": servers}), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- parsing / exit codes


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        ([], 2),
        (["--version"], 0),
        (["--help"], 0),
        (["bogus"], 2),
        (["install", "notaclient"], 2),
        (["install", "claude", "--scope", "galaxy"], 2),
        (["add", "x"], 2),  # needs --command or --url
        (["add", "x", "--command", "a", "--url", "b"], 2),
        (["search"], 2),
        (["import"], 2),  # --from is required
    ],
)
def test_usage_exit_codes(run: Run, argv: list[str], code: int) -> None:
    assert run(*argv)[0] == code


def test_init_writes_loadable_starter_config(run: Run, tmp_home: Path) -> None:
    code, out, _ = run("init")
    path = tmp_home / "config.toml"
    assert code == 0 and str(path) in out
    config = load_config(path)
    assert config.servers == {} and config.settings.idle_timeout == 600
    path.write_text("# mine\n", encoding="utf-8")
    assert run("init")[0] == 0 and path.read_text(encoding="utf-8") == "# mine\n"


def test_add_list_remove(run: Run, tmp_home: Path) -> None:
    code, _, err = run(
        "add", "github", "--command", "npx", "--arg=-y", "--arg", "@mcp/github",
        "--env", "TOKEN=${GH_TOKEN}", "--tag", "git", "--description", "GitHub repos",
    )  # fmt: skip
    assert code == 0 and "warning" not in err
    code, _, err = run("add", "remote", "--url", "https://r/mcp", "--header", "Authorization=Bearer ${K}")
    assert code == 0 and "description" in err

    spec = load_config(tmp_home / "config.toml").servers["github"]
    assert (
        spec.args == ("-y", "@mcp/github")
        and dict(spec.env) == {"TOKEN": "${GH_TOKEN}"}
        and spec.tags == ("git",)
    )

    code, out, _ = run("list", "--json")
    rows = {r["name"]: r for r in json.loads(out)}
    assert code == 0 and rows["remote"]["transport"] == "http" and rows["github"]["catalog"] == "not indexed"

    assert run("add", "github", "--command", "x")[0] == 2  # exists
    assert run("add", "github", "--command", "x", "--replace")[0] == 0
    assert run("add", "bad name!", "--command", "x")[0] == 2
    assert run("add", "e", "--command", "x", "--env", "NOEQUALS")[0] == 2
    assert run("add", "h", "--command", "x", "--header", "A=b")[0] == 2
    assert run("add", "u", "--url", "https://u", "--arg", "x")[0] == 2

    assert run("remove", "github")[0] == 0
    code, _, err = run("remove", "github")
    assert code == 1 and "no server" in err
    assert list(load_config(tmp_home / "config.toml").servers) == ["remote"]


def test_config_flag_and_config_errors(run: Run, tmp_path: Path) -> None:
    custom = tmp_path / "custom.toml"
    assert run("add", "a", "--command", "x", "--config", str(custom))[0] == 0
    assert "a" in load_config(custom).servers
    custom.write_text("[servers.a]\nnonsense = 1\n", encoding="utf-8")
    code, _, err = run("list", "--config", str(custom))
    assert code == 2 and err.startswith("error:") and "nonsense" in err


def test_search_uses_catalog_without_spawning(run: Run, tmp_home: Path) -> None:
    config = write_config(
        tmp_home,
        {
            "gh": {"description": "GitHub pull requests", "command": "definitely-not-installed"},
            "pg": {"description": "Postgres database queries", "command": "definitely-not-installed"},
        },
    )
    spec = load_config(config).servers["gh"]
    Catalog().update("gh", spec.fingerprint(), [ToolEntry("gh", "create_pull_request", "Open a new PR.", {})])

    code, out, _ = run("search", "pull", "request")
    assert code == 0 and "gh.create_pull_request  Open a new PR." in out
    code, out, _ = run("search", "database")
    assert "pg (not indexed; run `mcp-switchboard index pg`)" in out
    assert run("search", "x", "--server", "nope")[0] == 2

    code, out, _ = run("list")
    assert "1 tools" in out and "not indexed" in out


def test_call_rejects_bad_arguments_before_spawning(run: Run, tmp_home: Path) -> None:
    write_config(tmp_home, {"a": {"command": "definitely-not-installed"}})
    assert run("call", "a", "t", "--args", "{nope")[0] == 2
    assert run("call", "a", "t", "--args", "[1]")[0] == 2
    code, _, err = run("call", "zz", "t")
    assert code == 2 and "unknown server" in err


def test_index_tools_call_with_fake_server(
    run: Run, tmp_home: Path, tmp_path: Path, fake_server_cmd: Callable[..., tuple[str, list[str]]]
) -> None:
    marker = tmp_path / "marker.txt"
    command, args = fake_server_cmd("fake", marker_file=marker)
    fake = {"description": "Fake test server", "command": command, "args": args, "startup_timeout": 180}
    write_config(tmp_home, {"fake": fake})  # generous timeout: cold Python + mcp imports are slow on CI

    code, out, _ = run("index")
    assert code == 0 and out.startswith("fake: ") and "tools" in out
    assert run("index", "fake")[1].strip().endswith("(cached)")
    spawned = marker.read_text().count("\n")

    code, out, _ = run("tools", "fake")
    assert code == 0 and "echo" in out
    assert marker.read_text().count("\n") == spawned  # served from the cache

    code, out, _ = run("tools", "fake", "echo", "ech")
    assert code == 1 and json.loads(out)[0]["name"] == "echo"

    code, out, _ = run("call", "fake", "echo", "--args", '{"text": "hi"}')
    result = json.loads(out)
    assert code == 0 and not result.get("isError") and "hi" in json.dumps(result["content"])


def test_install_import_doctor_flow(run: Run, tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = Path.home()
    claude = home / ".claude.json"
    claude.write_text(
        json.dumps({"keep": 1, "mcpServers": {"gh": {"type": "stdio", "command": "npx", "args": ["gh"]}}}),
        encoding="utf-8",
    )
    original = claude.read_text(encoding="utf-8")

    code, out, _ = run("install", "claude", "--dry-run")
    assert code == 0 and "would add" in out and claude.read_text(encoding="utf-8") == original

    code, out, err = run("import", "--from", "claude", "--remove", "--dry-run")
    assert code == 0 and "Would import 1" in out and claude.read_text(encoding="utf-8") == original

    code, out, err = run("import", "--from", "claude", "--remove")
    assert code == 0 and "Imported 1 server(s)" in out and "Backup" in out and "description" in err
    assert "gh" in load_config(tmp_home / "config.toml").servers

    code, out, _ = run("install", "claude")
    assert code == 0 and "added 'switchboard'" in out
    data = json.loads(claude.read_text(encoding="utf-8"))
    assert data["keep"] == 1 and list(data["mcpServers"]) == ["switchboard"]

    monkeypatch.setattr(cli.shutil, "which", lambda name: "C:/bin/npx.cmd")
    code, out, _ = run("doctor")
    assert code == 0 and "claude (user" in out and "gateway installed as switchboard" in out

    assert run("uninstall", "claude")[0] == 0
    assert json.loads(claude.read_text(encoding="utf-8"))["mcpServers"] == {}


def test_install_all_uses_detected_clients(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clients.shutil, "which", lambda name: None)
    assert run("install", "all")[0] == 1  # nothing detected
    (Path.home() / ".cursor").mkdir()
    (Path.home() / ".gemini").mkdir()
    code, out, _ = run("install", "all")
    assert code == 0 and "cursor: added" in out and "gemini: added" in out
    assert (Path.home() / ".gemini" / "settings.json").exists()


def test_install_t3_prints_instructions(run: Run) -> None:
    code, out, _ = run("install", "t3")
    assert code == 0 and "T3 Code" in out and "mcp-switchboard.exe" in out


def test_client_errors_are_usage_errors(run: Run) -> None:
    code, _, err = run("install", "vscode")  # vscode is project-scope only
    assert code == 2 and "scope" in err


def test_doctor_reports_problems(run: Run, tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SB_TEST_MISSING", raising=False)
    write_config(
        tmp_home,
        {
            "nocmd": {"description": "d", "command": "definitely-not-installed-xyz"},
            "noenv": {"description": "d", "url": "https://x", "headers": {"A": "${SB_TEST_MISSING}"}},
        },
    )
    code, out, _ = run("doctor")
    assert code == 1
    assert "FAIL nocmd: command not found" in out and "FAIL noenv" in out and "SB_TEST_MISSING" in out
    (tmp_home / "config.toml").write_text("not = [valid", encoding="utf-8")
    assert run("doctor")[0] == 2


def test_doctor_reports_servers_the_gateway_does_not_cover(
    run: Run, tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(tmp_home, {"gh": {"description": "d", "command": "npx", "env": {"T": "${GITHUB_TOKEN}"}}})
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setattr(cli.shutil, "which", lambda name: "C:/bin/npx.cmd")
    (Path.home() / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "switchboard": {"command": "C:/bin/mcp-switchboard.exe", "args": ["serve"]},
                    "notion": {"type": "http", "url": "https://mcp.notion.com/mcp"},
                },
                "projects": {"C:/work/x": {"mcpServers": {"local1": {"command": "npx"}}}},
            }
        ),
        encoding="utf-8",
    )
    codex = Path.home() / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex.write_text('[mcp_servers.switchboard]\ncommand = "mcp-switchboard"\nargs = ["serve"]\n', encoding="utf-8")

    code, out, _ = run("doctor")
    assert code == 0 and "gateway installed as switchboard" in out
    assert "notion (stays there: remote server without static auth headers" in out
    assert "local-scope servers in C:/work/x: local1" in out and "claude mcp remove -s local" in out
    assert "'switchboard' entry does not forward GITHUB_TOKEN, MCP_SWITCHBOARD_HOME" in out

    code, _, err = run("import", "--from", "claude", "--dry-run")
    assert code == 0 and "local-scope servers in C:/work/x: local1" in err


# --------------------------------------------------------------------------- event log


def _logged(tmp_home: Path) -> list[dict[str, object]]:
    files = sorted((tmp_home / "logs" / "events").glob("*/*.jsonl"))
    events = [json.loads(line) for f in files for line in f.read_text(encoding="utf-8").splitlines()]
    return sorted(events, key=lambda e: str(e["ts"]))


def test_cli_call_and_index_write_events(
    run: Run, tmp_home: Path, tmp_path: Path, fake_server_cmd: Callable[..., tuple[str, list[str]]]
) -> None:
    command, args = fake_server_cmd("fake", marker_file=tmp_path / "marker.txt")
    write_config(tmp_home, {"fake": {"description": "Fake", "command": command, "args": args, "startup_timeout": 180}})

    code, out, _ = run("call", "fake", "echo", "--args", '{"text": "hi", "api_key": "sk-1"}')
    assert code == 0
    meta = json.loads(out)["_meta"]["io.mcp-switchboard/call"]
    assert meta["server"] == "fake" and meta["cold_start"] is True
    assert run("index", "fake", "--force")[0] == 0

    events = _logged(tmp_home)
    assert {e["client"]["name"] for e in events} == {"mcp-switchboard-cli"}  # type: ignore[index]
    assert len({e["gw"] for e in events}) == 2  # one file per command run
    call = next(e for e in events if e["event"] == "call")
    assert call["call_id"] == meta["call_id"] and call["tool"] == "echo" and "sk-1" not in str(call["args_preview"])
    starts = [(e["reason"]) for e in events if e["event"] == "upstream_start"]
    stops = [(e["reason"]) for e in events if e["event"] == "upstream_stop"]
    assert starts == ["call", "index"] and stops == ["shutdown", "manual"]

    code, out, _ = run("events")
    assert code == 0 and "fake.echo" in out and "mcp-switchboard-cli" in out and "started for index" in out
    code, out, _ = run("events", "--json", "--server", "fake", "--since", "1h")
    assert code == 0 and all(json.loads(line)["server"] == "fake" for line in out.splitlines())
    assert len(run("events", "-n", "2")[1].splitlines()) == 2
    assert run("events", "--since", "yesterday-ish")[0] == 2


def test_cli_call_failure_is_logged(run: Run, tmp_home: Path) -> None:
    write_config(tmp_home, {"a": {"command": "definitely-not-installed-xyz", "startup_timeout": 30}})
    code, _, err = run("call", "a", "t")
    assert code == 1 and "failed to start" in err
    (call,) = [e for e in _logged(tmp_home) if e["event"] == "call"]
    assert call["error_kind"] == "start_failed" and call["is_error"] is True


def test_events_can_be_disabled(run: Run, tmp_home: Path) -> None:
    path = tmp_home / "config.toml"
    path.write_text('[settings]\nevents = false\n\n[servers.a]\ncommand = "definitely-not-installed-xyz"\n')
    assert run("call", "a", "t")[0] == 1
    assert _logged(tmp_home) == []
    code, out, err = run("events")
    assert code == 0 and out == "" and "no events" in err
    assert "events disabled" in run("doctor")[1]


def test_doctor_reports_the_event_log(run: Run, tmp_home: Path) -> None:
    write_config(tmp_home, {})
    out = run("doctor")[1]
    assert f"ok   events {tmp_home / 'logs' / 'events'} (kept 30 days)" in out


# --------------------------------------------------------------------------- v0.3: pin / search --explain / bench


def _index(name: str, *tools: str) -> None:
    spec = load_config(cli.default_config_path()).servers[name]
    entries = [
        ToolEntry(server=name, name=t, description=f"{t.replace('_', ' ')} tool.", input_schema={"type": "object"})
        for t in tools
    ]
    Catalog().update(name, spec.fingerprint(), entries)


def _event_log(tmp_home: Path, calls: list[tuple[str, str]]) -> None:
    from datetime import UTC, datetime

    day = tmp_home / "logs" / "events" / datetime.now(UTC).date().isoformat()
    day.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"v": 1, "event": "call", "server": s, "tool": t, "is_error": False}) for s, t in calls]
    (day / "gw.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_pin_add_list_remove(run: Run, tmp_home: Path) -> None:
    path = write_config(tmp_home, {"music": {"command": "x"}, "blender": {"command": "y"}})
    _index("blender", "get_scene_info", "render")
    code, out, err = run("pin", "add", "blender__get_scene_info", "music", "blender__nope")
    assert code == 0 and "Pinned" in out
    assert "music: not indexed" in err and "blender__nope: tool not in catalog" in err
    assert load_config(path).pins == ("blender__get_scene_info", "music", "blender__nope")
    code, out, _ = run("pin", "list")
    assert code == 0 and "blender__get_scene_info  ok" in out
    assert run("pin", "add", "musci__play")[0] == 2
    assert "did you mean 'music'" in run("pin", "add", "musci__play")[2]
    code, out, _ = run("pin", "remove", "music", "blender__nope", "--config", str(path))
    assert code == 0 and load_config(path).pins == ("blender__get_scene_info",)
    assert run("pin", "remove", "music")[0] == 2
    code, out, _ = run("doctor")
    assert "warn pin" not in out
    run("pin", "add", "blender__gone")
    code, out, _ = run("doctor")
    assert "warn pin: blender__gone: tool not in catalog" in out


def test_pin_top(run: Run, tmp_home: Path) -> None:
    path = write_config(tmp_home, {"music": {"command": "x"}, "blender": {"command": "y"}})
    _event_log(tmp_home, [("music", "play")] * 3 + [("blender", "render")] * 2 + [("gone", "x")] * 9)
    run("pin", "add", "music__pause")
    code, out, _ = run("pin", "top", "1")
    assert code == 0 and "music__play  3 calls" in out
    assert load_config(path).pins == ("music__pause", "music__play")
    code, out, _ = run("pin", "top", "5", "--since", "7d", "--replace")
    assert code == 0 and load_config(path).pins == ("music__play", "blender__render")
    assert run("pin", "top", "0")[0] == 2


def test_search_explain_uses_aliases_and_usage(run: Run, tmp_home: Path) -> None:
    path = write_config(tmp_home, {"music": {"command": "x", "description": "Music player"}})
    path.write_text(path.read_text(encoding="utf-8") + '\n[aliases]\ntune = "play"\n', encoding="utf-8")
    _index("music", "play", "play_favorite", "pause")
    _event_log(tmp_home, [("music", "play_favorite")] * 50)
    code, out, _ = run("search", "tune", "--explain")
    assert code == 0 and "confidence:" in out
    lines = out.splitlines()
    assert lines[1].startswith("music.play_favorite")  # usage lifted it over `play`
    assert "usage=" in out and "alias:tune=play" in out and "usage:50" in out


def test_bench(run: Run, tmp_home: Path) -> None:
    write_config(tmp_home, {"music": {"command": "x"}, "blender": {"command": "y"}})
    _index("music", *[f"tool_{i}" for i in range(40)])
    code, out, _ = run("bench", "--json")
    data = json.loads(out)
    assert code == 0 and data["per_server"]["music"] > 0 and data["unindexed"] == ["blender"]
    code, out, _ = run("bench")
    assert code == 0 and "eager" in out and "lazy" in out and "not indexed" in out
