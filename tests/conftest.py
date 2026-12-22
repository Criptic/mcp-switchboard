"""Shared fixtures: an isolated home directory, the fake upstream server and config factories."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import tomlkit

from mcp_switchboard.config import Config, load_config

FAKE_SERVER = Path(__file__).parent / "fixtures" / "fake_server.py"

FakeServerCmd = Callable[..., tuple[str, list[str]]]
MakeConfig = Callable[..., Config]


def process_alive(pid: int) -> bool:
    """Whether process ``pid`` exists and has not exited (used to prove process-tree cleanup)."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.fixture
def anyio_backend() -> str:
    """Run async tests on asyncio only (the stdio transport is exercised on Windows via asyncio)."""
    return "asyncio"


@pytest.fixture(autouse=True)
def tmp_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every home/state location at a fresh tmp dir; returns ``$MCP_SWITCHBOARD_HOME``.

    Autouse so no test can ever read or write the real ``~``: ``HOME``, ``USERPROFILE``,
    ``CODEX_HOME`` and ``MCP_SWITCHBOARD_HOME`` all live under one tmp "home" directory
    (separate from ``tmp_path``, which stays empty for the test itself).
    """
    home = tmp_path_factory.mktemp("home")
    state = home / ".mcp-switchboard"
    state.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("MCP_SWITCHBOARD_HOME", str(state))
    monkeypatch.delenv("MCP_SWITCHBOARD_CONFIG", raising=False)
    return state


def _fake_server_cmd(name: str = "fake", **opts: Any) -> tuple[str, list[str]]:
    """Command line for the fake server; ``opts`` map to its flags (``startup_delay=1`` → ``--startup-delay 1``).

    ``True`` adds a bare flag, ``False``/``None`` omit it, lists/tuples are comma-joined.
    """
    args = [str(FAKE_SERVER), "--name", name]
    for key, value in opts.items():
        flag = "--" + key.replace("_", "-")
        if value is True:
            args.append(flag)
        elif value is False or value is None:
            continue
        elif isinstance(value, list | tuple):
            args += [flag, ",".join(map(str, value))]
        else:
            args += [flag, str(value)]
    return sys.executable, args


@pytest.fixture
def fake_server_cmd() -> FakeServerCmd:
    """Factory: ``fake_server_cmd(name="fake", **opts) -> (sys.executable, args)``."""
    return _fake_server_cmd


def _make_config(tmp_path: Path, servers: dict[str, dict[str, Any]], settings: dict[str, Any] | None = None) -> Config:
    """Write ``tmp_path/config.toml`` from plain tables and load it through the real parser."""
    data: dict[str, Any] = {"servers": servers}
    if settings:
        data["settings"] = settings
    path = tmp_path / "config.toml"
    path.write_text(tomlkit.dumps(data), encoding="utf-8")
    return load_config(path)


@pytest.fixture
def make_config() -> MakeConfig:
    """Factory: ``make_config(tmp_path, servers, settings=None) -> Config`` (written to ``tmp_path/config.toml``)."""
    return _make_config
