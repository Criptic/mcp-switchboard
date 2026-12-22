"""secrets.env: ${VAR} values from the state home, below the process environment."""
from __future__ import annotations

from mcp_switchboard.config import load_config, load_secrets


def _spec(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[servers.remote]\nurl = "https://mcp.example.com/mcp"\nheaders = { Authorization = "Bearer ${SB_TEST_TOKEN}" }\n',
        encoding="utf-8",
    )
    return load_config(path).servers["remote"]


def test_secrets_file_feeds_expansion(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_SWITCHBOARD_HOME", str(tmp_path))
    monkeypatch.delenv("SB_TEST_TOKEN", raising=False)
    (tmp_path / "secrets.env").write_text('# c\n\nexport SB_TEST_TOKEN="abc=1"\nbad line\n', encoding="utf-8")
    assert load_secrets() == {"SB_TEST_TOKEN": "abc=1"}
    assert _spec(tmp_path).resolved().headers["Authorization"] == "Bearer abc=1"


def test_environment_wins_and_missing_file_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_SWITCHBOARD_HOME", str(tmp_path))
    assert load_secrets() == {}
    (tmp_path / "secrets.env").write_text("SB_TEST_TOKEN=file\n", encoding="utf-8")
    monkeypatch.setenv("SB_TEST_TOKEN", "env")
    assert _spec(tmp_path).resolved().headers["Authorization"] == "Bearer env"
