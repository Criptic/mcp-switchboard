"""Tests for config loading, validation, env expansion and TOML write-back."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from mcp_switchboard.config import (
    Config,
    ConfigError,
    ServerSpec,
    Settings,
    default_config_path,
    expand_env,
    load_config,
    parse_config,
    remove_server,
    save_pins,
    save_server,
    server_to_toml_table,
    split_pin,
    state_home,
)

EXAMPLE = """\
# My switchboard config
[settings]
idle_timeout = 120   # two minutes
expose = "activate"

[servers.github]
description = "GitHub: repos, issues, pull requests, code search"
tags = ["git", "pr"]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]
env = { GITHUB_PERSONAL_ACCESS_TOKEN = "${GITHUB_TOKEN}" }
idle_timeout = 30
deny_tools = ["delete_*"]

# Linear lives in the cloud
[servers.linear]
description = "Linear issue tracker"
url = "https://mcp.linear.app/mcp"
headers = { Authorization = "Bearer ${LINEAR_API_KEY}" }

[servers.legacy]
url = "https://old.example/sse"
transport = "sse"
enabled = false

[profiles.codex]
servers = ["github", "legacy"]
"""


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(home))
    monkeypatch.delenv("MCP_SWITCHBOARD_HOME", raising=False)
    monkeypatch.delenv("MCP_SWITCHBOARD_CONFIG", raising=False)
    return home


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(EXAMPLE, encoding="utf-8")
    return path


def _err(data: dict) -> str:
    with pytest.raises(ConfigError) as info:
        parse_config(data)
    return str(info.value)


# ------------------------------------------------------------------ paths


def test_paths(tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert state_home() == isolated_home / ".mcp-switchboard"
    assert default_config_path() == isolated_home / ".mcp-switchboard" / "config.toml"
    monkeypatch.setenv("MCP_SWITCHBOARD_HOME", str(tmp_path / "state"))
    assert state_home() == tmp_path / "state"
    assert default_config_path() == tmp_path / "state" / "config.toml"
    monkeypatch.setenv("MCP_SWITCHBOARD_CONFIG", str(tmp_path / "x.toml"))
    assert default_config_path() == tmp_path / "x.toml"


# ------------------------------------------------------------------ loading


def test_load_example(config_file: Path) -> None:
    cfg = load_config(config_file)
    assert cfg.path == config_file
    assert cfg.settings == Settings(idle_timeout=120, expose="activate")
    assert list(cfg.servers) == ["github", "linear", "legacy"]
    gh = cfg.servers["github"]
    assert gh.transport == "stdio" and gh.command == "npx"
    assert gh.args == ("-y", "@modelcontextprotocol/server-github")
    assert gh.env == {"GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_TOKEN}"}  # not expanded at load
    assert gh.tags == ("git", "pr")
    assert cfg.servers["linear"].transport == "http"
    assert cfg.servers["legacy"].transport == "sse"
    assert [s.name for s in cfg.enabled_servers()] == ["github", "linear"]
    assert cfg.profiles == {"codex": ("github", "legacy")}


def test_missing_file_is_empty_config(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "nope.toml")
    assert cfg.servers == {} and cfg.profiles == {} and cfg.settings == Settings()


def test_load_default_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config_file: Path) -> None:
    monkeypatch.setenv("MCP_SWITCHBOARD_CONFIG", str(config_file))
    assert "github" in load_config().servers


def test_invalid_toml_names_file(tmp_path: Path) -> None:
    path = tmp_path / "bad.toml"
    path.write_text("[servers.x\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(path)


def test_load_error_is_prefixed_with_path(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text("[servers.x]\ndescription = 'no launch info'\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"c\.toml: servers\.x: needs either 'command' or 'url'"):
        load_config(path)


# ------------------------------------------------------------------ validation


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"servers": {"github": {}}}, "servers.github: needs either 'command' or 'url'"),
        ({"servers": {"g": {"command": "x", "url": "http://x"}}}, "servers.g: set either 'command' or 'url', not both"),
        ({"servers": {"g": {"comand": "x"}}}, "servers.g: unknown key 'comand' (did you mean 'command'?)"),
        ({"server": {}}, "unknown key 'server' (did you mean 'servers'?)"),
        ({"settings": {"idle_timout": 1}}, "settings: unknown key 'idle_timout' (did you mean 'idle_timeout'?)"),
        ({"settings": {"expose": "all"}}, "settings.expose: must be one of 'discovery', 'activate'"),
        ({"settings": {"call_timeout": 0}}, "settings.call_timeout: must be > 0"),
        ({"settings": {"idle_timeout": -1}}, "settings.idle_timeout: must be >= 0"),
        ({"settings": {"max_running": 0}}, "settings.max_running: expected an integer >= 1"),
        ({"servers": {"bad name": {"command": "x"}}}, "servers.bad name: invalid server name"),
        ({"servers": {"g": {"command": "x", "args": "-y"}}}, "servers.g.args: expected a list of strings"),
        ({"servers": {"g": {"command": "x", "env": {"A": True}}}}, "servers.g.env.A: expected a string"),
        ({"servers": {"g": {"command": "x", "keep_alive": "yes"}}}, "servers.g.keep_alive: expected true or false"),
        ({"servers": {"g": {"command": "x", "transport": "http"}}}, "servers.g: transport 'http' needs 'url'"),
        ({"servers": {"g": {"url": "http://x", "transport": "stdio"}}}, "servers.g: transport 'stdio' needs 'command'"),
        ({"servers": {"g": {"url": "http://x", "transport": "ws"}}}, "servers.g.transport: must be one of"),
        ({"servers": {"g": {"command": ""}}}, "servers.g.command: must not be empty"),
        ({"servers": {"g": "npx"}}, "servers.g: expected a table"),
        (
            {"servers": {"github": {"command": "x"}}, "profiles": {"p": {"servers": ["gihub"]}}},
            "profiles.p.servers: unknown server 'gihub' (did you mean 'github'?)",
        ),
        ({"profiles": {"p": {"server": []}}}, "profiles.p: unknown key 'server' (did you mean 'servers'?)"),
        ({"settings": {"events": "yes"}}, "settings.events: expected true or false"),
        ({"settings": {"forward_instructions": 1}}, "settings.forward_instructions: expected true or false"),
        ({"settings": {"event_retention_days": -1}}, "settings.event_retention_days: expected an integer >= 0"),
        ({"settings": {"event_retention_days": 1.5}}, "settings.event_retention_days: expected an integer >= 0"),
        ({"settings": {"event_retention": 3}}, "(did you mean 'event_retention_days'?)"),
        ({"servers": {"g": {"command": "x", "dynamic_tools": "y"}}}, "servers.g.dynamic_tools: expected true or false"),
    ],
)
def test_validation_errors(data: dict, message: str) -> None:
    assert message in _err(data)


def test_transport_inference() -> None:
    cfg = parse_config(
        {
            "servers": {
                "a": {"url": "https://x/sse"},  # '/sse' suffix does not switch transport
                "b": {"url": "https://x/sse", "transport": "sse"},
                "c": {"command": "uvx"},
            }
        }
    )
    assert [s.transport for s in cfg.servers.values()] == ["http", "sse", "stdio"]


def test_numeric_env_values_are_stringified() -> None:
    cfg = parse_config({"servers": {"g": {"command": "x", "env": {"PORT": 8080}}}})
    assert cfg.servers["g"].env == {"PORT": "8080"}


# ------------------------------------------------------------------ Config helpers


def test_for_profile(config_file: Path) -> None:
    cfg = load_config(config_file)
    assert cfg.for_profile(None) is cfg
    codex = cfg.for_profile("codex")
    assert list(codex.servers) == ["github", "legacy"]
    with pytest.raises(ConfigError, match="unknown profile 'codx' \\(did you mean 'codex'\\?\\)"):
        cfg.for_profile("codx")


def test_effective(config_file: Path) -> None:
    cfg = load_config(config_file)
    assert cfg.effective(cfg.servers["github"], "idle_timeout") == 30
    assert cfg.effective(cfg.servers["linear"], "idle_timeout") == 120
    assert cfg.effective(cfg.servers["linear"], "call_timeout") == 300
    with pytest.raises(ValueError):
        cfg.effective(cfg.servers["linear"], "description")


def test_config_is_immutable(config_file: Path) -> None:
    cfg = load_config(config_file)
    with pytest.raises(TypeError):
        cfg.servers["x"] = cfg.servers["github"]  # type: ignore[index]
    with pytest.raises(TypeError):
        cfg.servers["github"].env["X"] = "y"  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.servers["github"].name = "z"  # type: ignore[misc]


# ------------------------------------------------------------------ ServerSpec


def test_spec_normalises_inputs_and_is_hashable() -> None:
    spec = ServerSpec(name="s", command="x", args=["a"], env={"K": "v"}, tags=["t"])  # type: ignore[arg-type]
    assert spec.args == ("a",) and spec.tags == ("t",)
    hash(spec)


def test_fingerprint() -> None:
    base = ServerSpec(name="s", command="npx", args=("a",), env={"K": "${TOKEN}"})
    assert base.fingerprint() == ServerSpec(name="s", command="npx", args=("a",), env={"K": "${TOKEN}"}).fingerprint()
    assert len(base.fingerprint()) == 64
    unchanged = dataclasses.replace(base, description="new", tags=("x",), idle_timeout=5, enabled=False)
    assert unchanged.fingerprint() == base.fingerprint()
    for changed in (
        dataclasses.replace(base, args=("b",)),
        dataclasses.replace(base, env={"K": "${OTHER}"}),
        dataclasses.replace(base, env={"K2": "${TOKEN}"}),
        dataclasses.replace(base, cwd="C:/x"),
        dataclasses.replace(base, command="uvx"),
    ):
        assert changed.fingerprint() != base.fingerprint()
    http = ServerSpec(name="h", url="https://x", transport="http", headers={"A": "1"})
    assert http.fingerprint() != dataclasses.replace(http, headers={"A": "2"}).fingerprint()
    assert http.fingerprint() != dataclasses.replace(http, transport="sse").fingerprint()


def test_tool_allowed() -> None:
    spec = ServerSpec(name="s", command="x", allow_tools=("get_*", "list_*", "delete_temp"), deny_tools=("*_secret",))
    assert spec.tool_allowed("get_issue")
    assert spec.tool_allowed("delete_temp")
    assert not spec.tool_allowed("delete_repo")
    assert not spec.tool_allowed("get_secret")
    assert not spec.tool_allowed("GET_issue")  # case-sensitive on every platform
    assert ServerSpec(name="d", command="x").tool_allowed("anything")


# ------------------------------------------------------------------ env expansion


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("plain", "plain"),
        ("${A}", "alpha"),
        ("x-${A}-${B}", "x-alpha-beta"),
        ("${MISSING:-fallback}", "fallback"),
        ("${EMPTY:-fallback}", "fallback"),
        ("${A:-fallback}", "alpha"),
        ("${MISSING:-}", ""),
        ("cost $$5 and $$${A}", "cost $5 and $alpha"),
        ("$HOME stays", "$HOME stays"),
        ("trailing $", "trailing $"),
    ],
)
def test_expand_env(value: str, expected: str) -> None:
    env = {"A": "alpha", "B": "beta", "EMPTY": ""}
    assert expand_env(value, env) == expected


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("${MISSING}", "'MISSING' is not set"),
        ("${1BAD}", "invalid variable reference"),
        ("${A", "unterminated"),
    ],
)
def test_expand_env_errors(value: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        expand_env(value, {"A": "x"})


def test_expand_env_uses_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWB_TEST_VAR", "from-os")
    assert expand_env("${SWB_TEST_VAR}") == "from-os"


def test_resolved(monkeypatch: pytest.MonkeyPatch, config_file: Path) -> None:
    cfg = load_config(config_file)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    gh = cfg.servers["github"].resolved()
    assert gh.env == {"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_secret"}
    assert cfg.servers["github"].env["GITHUB_PERSONAL_ACCESS_TOKEN"] == "${GITHUB_TOKEN}"

    monkeypatch.delenv("LINEAR_API_KEY", raising=False)
    with pytest.raises(ConfigError, match=r"servers\.linear\.headers\.Authorization: .*'LINEAR_API_KEY' is not set"):
        cfg.servers["linear"].resolved()

    spec = ServerSpec(name="s", command="${TOOL:-npx}", args=("--dir", "${D}"), cwd="${D}", env={})
    monkeypatch.setenv("D", "C:/work")
    out = spec.resolved()
    assert (out.command, out.args, out.cwd) == ("npx", ("--dir", "C:/work"), "C:/work")


# ------------------------------------------------------------------ write-back


def test_server_to_toml_table_minimal() -> None:
    assert server_to_toml_table(ServerSpec(name="a", command="npx")) == {"command": "npx"}
    assert server_to_toml_table(ServerSpec(name="b", url="https://x", transport="http")) == {"url": "https://x"}
    full = ServerSpec(
        name="c", description="d", tags=("t",), url="https://x/sse", transport="sse",
        headers={"H": "v"}, idle_timeout=5, keep_alive=True, enabled=False,
        allow_tools=("get_*",), deny_tools=("x",),
    )
    assert server_to_toml_table(full) == {
        "description": "d", "tags": ["t"], "url": "https://x/sse", "transport": "sse",
        "headers": {"H": "v"}, "idle_timeout": 5, "keep_alive": True, "enabled": False,
        "allow_tools": ["get_*"], "deny_tools": ["x"],
    }


def test_save_server_roundtrip_preserves_comments(config_file: Path) -> None:
    spec = ServerSpec(
        name="fs", description="Files", command="npx", args=("-y", "server-fs", "C:/work"),
        env={"TOKEN": "${FS_TOKEN}"}, deny_tools=("write_*",),
    )
    save_server(config_file, spec)
    text = config_file.read_text(encoding="utf-8")
    for keep in ("# My switchboard config", "# two minutes", "# Linear lives in the cloud", "[profiles.codex]"):
        assert keep in text
    assert "[servers.fs]" in text and 'env = {TOKEN = "${FS_TOKEN}"}' in text
    cfg = load_config(config_file)
    assert cfg.servers["fs"] == spec
    assert list(cfg.servers) == ["github", "linear", "legacy", "fs"]


def test_save_server_existing_requires_replace(config_file: Path) -> None:
    new = ServerSpec(name="github", description="replaced", command="uvx", args=("gh-mcp",))
    with pytest.raises(ConfigError, match="already exists"):
        save_server(config_file, new)
    save_server(config_file, new, replace=True)
    cfg = load_config(config_file)
    assert cfg.servers["github"] == new
    assert list(cfg.servers) == ["github", "linear", "legacy"]  # position kept
    assert "# Linear lives in the cloud" in config_file.read_text(encoding="utf-8")


def test_save_server_creates_file_and_dirs(tmp_path: Path) -> None:
    path = tmp_path / "deep" / "dir" / "config.toml"
    spec = ServerSpec(name="linear", url="https://mcp.linear.app/mcp", transport="http",
                      headers={"Authorization": "Bearer ${KEY}"})
    save_server(path, spec)
    assert load_config(path).servers["linear"] == spec
    assert [p.name for p in path.parent.iterdir()] == ["config.toml"]  # no temp files left


def test_save_server_rejects_invalid_spec(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    with pytest.raises(ConfigError, match="invalid server name"):
        save_server(path, ServerSpec(name="bad name", command="x"))
    with pytest.raises(ConfigError, match="needs either 'command' or 'url'"):
        save_server(path, ServerSpec(name="empty"))
    assert not path.exists()


def test_remove_server(config_file: Path, tmp_path: Path) -> None:
    assert remove_server(config_file, "legacy") is True
    cfg = load_config(config_file)
    assert "legacy" not in cfg.servers
    assert cfg.profiles["codex"] == ("github",)  # dangling profile reference removed too
    assert "# My switchboard config" in config_file.read_text(encoding="utf-8")
    assert remove_server(config_file, "legacy") is False
    assert remove_server(tmp_path / "missing.toml", "x") is False


def test_parse_config_returns_config_type() -> None:
    assert isinstance(parse_config({}), Config)


def test_monitoring_settings_and_dynamic_tools() -> None:
    defaults = parse_config({}).settings
    assert (defaults.events, defaults.event_retention_days, defaults.forward_instructions) == (True, 30, True)
    cfg = parse_config(
        {
            "settings": {"events": False, "event_retention_days": 0, "forward_instructions": False},
            "servers": {"colab": {"command": "uvx", "dynamic_tools": True, "keep_alive": True}},
        }
    )
    assert cfg.settings == Settings(events=False, event_retention_days=0, forward_instructions=False)
    spec = cfg.servers["colab"]
    assert spec.dynamic_tools and server_to_toml_table(spec)["dynamic_tools"] is True
    assert "dynamic_tools" not in server_to_toml_table(ServerSpec(name="a", command="x"))
    assert spec.fingerprint() == ServerSpec(name="colab", command="uvx").fingerprint()  # not launch-relevant


V03 = """\
# pins first
pin = ["github__create_issue", "linear"]

[settings]
result_budget_bytes = 1000
spool_ttl_hours = 2
detach_max = 3
breaker_failures = 5
breaker_cooldown = 12.5
usage_boost = 0
usage_window_days = 7

[aliases]
k8s = "kubernetes"
NB = "notebook"

[servers.github]
command = "npx"

[servers.linear]
url = "https://mcp.linear.app/mcp"

[servers.gh__x]
command = "x"

[profiles.codex]
servers = ["github"]
pin = ["github"]

[profiles.cloud]
servers = ["linear"]
"""


def test_v03_settings_pins_aliases(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(V03, encoding="utf-8")
    cfg = load_config(path)
    s = cfg.settings
    assert (s.result_budget_bytes, s.spool_ttl_hours, s.detach_max) == (1000, 2.0, 3)
    assert (s.breaker_failures, s.breaker_cooldown, s.usage_boost, s.usage_window_days) == (5, 12.5, 0.0, 7)
    assert Settings().result_budget_bytes == 32768 and Settings().usage_boost == 0.5
    assert cfg.pins == ("github__create_issue", "linear")
    assert cfg.pinned() == [("github", "create_issue"), ("linear", None)]
    assert dict(cfg.aliases) == {"k8s": "kubernetes", "NB": "notebook"}
    assert cfg.for_profile("codex").pins == ("github",)  # the profile's own pin list
    assert cfg.for_profile("cloud").pins == ("linear",)  # top-level pins outside the profile dropped
    assert parse_config({}).pins == () and dict(parse_config({}).aliases) == {}


def test_split_pin_prefers_longest_server_name() -> None:
    names = ["gh", "gh__x"]
    assert split_pin("gh", names) == ("gh", None)
    assert split_pin("gh__x", names) == ("gh__x", None)
    assert split_pin("gh__x__tool", names) == ("gh__x", "tool")
    assert split_pin("gh__tool__y", names) == ("gh", "tool__y")
    assert split_pin("nope__t", names) is None and split_pin("gh__", names) is None


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"pin": ["githb__x"], "servers": {"github": {"command": "c"}}}, "did you mean 'github'"),
        ({"pin": "github"}, "pin: expected a list of strings"),
        ({"profiles": {"p": {"servers": [], "pin": ["zzz"]}}}, "profiles.p.pin"),
        ({"aliases": {"k8s": 3}}, "aliases.k8s: expected a non-empty string"),
        ({"settings": {"detach_max": 0}}, "settings.detach_max"),
        ({"settings": {"result_budget_bytes": -1}}, "settings.result_budget_bytes"),
        ({"settings": {"breaker_cooldown": 0}}, "settings.breaker_cooldown"),
        ({"settings": {"usage_bost": 1}}, "did you mean 'usage_boost'"),
        ({"alias": {}}, "did you mean 'aliases'"),
    ],
)
def test_v03_validation(data: dict, message: str) -> None:
    assert message in _err(data)


def test_save_pins_preserves_comments(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(V03.replace('pin = ["github__create_issue", "linear"]\n', ""), encoding="utf-8")
    save_pins(path, ["github__create_issue", "github__create_issue", "linear"])
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# pins first\npin = ") and "k8s = \"kubernetes\"" in text
    assert load_config(path).pins == ("github__create_issue", "linear")
    save_pins(path, ["linear"])
    assert load_config(path).pins == ("linear",)
    with pytest.raises(ConfigError, match="does not name a configured server"):
        save_pins(path, ["nope"])
    save_pins(path, [])
    assert "pin = " not in path.read_text(encoding="utf-8").split("[settings]")[0]
    assert load_config(path).for_profile("codex").pins == ("github",)


def test_remove_server_drops_its_pins(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(V03, encoding="utf-8")
    assert remove_server(path, "github")
    cfg = load_config(path)
    assert cfg.pins == ("linear",) and "codex" in cfg.profiles and cfg.profile_pins["codex"] == ()


def test_example_config_loads() -> None:
    cfg = load_config(Path(__file__).parent.parent / "examples" / "config.toml")
    assert cfg.pins and cfg.aliases["k8s"] == "kubernetes"
    assert cfg.for_profile("codex").pins == ("postgres__execute_sql",)


def test_save_pins_keeps_comments_inside_a_multiline_list(tmp_path: Path) -> None:
    """S3: the existing pin array is edited in place, so comments on kept entries survive."""
    path = tmp_path / "config.toml"
    path.write_text(
        'pin = [\n  "music",  # speakers\n  "old",  # going away\n  # blender later\n]\n'
        '[servers.music]\ncommand = "x"\n[servers.old]\ncommand = "x"\n[servers.blender]\ncommand = "x"\n',
        encoding="utf-8",
    )
    save_pins(path, ["music", "blender"])
    text = path.read_text(encoding="utf-8")
    assert '"music",  # speakers' in text and "# blender later" in text and '"old"' not in text
    assert load_config(path).pins == ("music", "blender")


def test_remove_server_keeps_pins_of_a_longer_named_server(tmp_path: Path) -> None:
    """S4: removing server ``a`` keeps the pins of server ``a__b`` (longest-server resolution)."""
    path = tmp_path / "config.toml"
    path.write_text(
        'pin = ["a", "a__b", "a__b__tool", "a__tool"]\n'
        '[servers.a]\ncommand = "x"\n[servers.a__b]\ncommand = "y"\n'
        '[profiles.p]\nservers = ["a", "a__b"]\npin = ["a__tool", "a__b__tool"]\n',
        encoding="utf-8",
    )
    assert remove_server(path, "a")
    cfg = load_config(path)
    assert cfg.pins == ("a__b", "a__b__tool") and cfg.profile_pins["p"] == ("a__b__tool",)
