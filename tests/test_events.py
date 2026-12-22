"""The event log writer, contract helpers (args_digest, redaction), retention and the reader."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import mcp_types as types
import pytest

from mcp_switchboard import events
from mcp_switchboard.events import (
    RESULT_META_KEY,
    CallTrace,
    EventLog,
    EventReader,
    args_digest,
    args_preview,
    call_tool_arguments,
    cleanup_events,
    format_event,
    redact,
    scrub_text,
    secret_values,
    utc_timestamp,
    with_call_meta,
)

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def read_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --------------------------------------------------------------------------- contract vectors


def test_args_digest_contract_vectors() -> None:
    assert args_digest({"code": "print(1)", "b": [1, 2.5, "ü"]}) == "bd1792350f6ac0b9"
    assert args_digest({}) == "44136fa355b3678a"
    assert args_digest(None) == "44136fa355b3678a"


@pytest.mark.parametrize(
    "request_args",
    [
        {"server": "s", "tool": "t", "arguments": {"code": "print(1)", "b": [1, 2.5, "ü"]}},
        {"server": "s", "tool": "t", "arguments": '{"b": [1, 2.5, "ü"], "code": "print(1)"}'},
        {"server": "s", "tool": "t", "code": "print(1)", "b": [1, 2.5, "ü"]},  # flat
        # a null or blank `arguments` is absent, as in the gateway (and as documented in DESIGN.md)
        {"server": "s", "tool": "t", "arguments": None, "code": "print(1)", "b": [1, 2.5, "ü"]},
        {"server": "s", "tool": "t", "arguments": "", "code": "print(1)", "b": [1, 2.5, "ü"]},
    ],
)
def test_call_tool_arguments_normalize_to_the_inner_arguments(request_args: dict[str, Any]) -> None:
    assert args_digest(call_tool_arguments(request_args)) == "bd1792350f6ac0b9"


def test_call_tool_arguments_without_any_is_empty() -> None:
    assert call_tool_arguments({"server": "s", "tool": "t"}) == {}
    assert args_digest(call_tool_arguments({"server": "s", "tool": "t", "arguments": None})) == "44136fa355b3678a"


@pytest.mark.parametrize(
    ("request_args", "digest"),
    [
        # a JSON string is decoded first: "null" (or an encoded blank string) is then absent, as in the gateway
        ({"server": "s", "tool": "t", "arguments": "null"}, "44136fa355b3678a"),
        ({"server": "s", "tool": "t", "arguments": "null", "a": 1}, "015abd7f5cc57a2d"),
        ({"server": "s", "tool": "t", "arguments": '""', "a": 1}, "015abd7f5cc57a2d"),
        ({"server": "s", "tool": "t", "arguments": " ", "a": 1}, "015abd7f5cc57a2d"),
    ],
)
def test_call_tool_arguments_decode_before_treating_null_as_absent(request_args: dict[str, Any], digest: str) -> None:
    assert args_digest({"a": 1}) == "015abd7f5cc57a2d"
    assert args_digest(call_tool_arguments(request_args)) == digest


def test_redaction_masks_secret_keys_recursively_and_cuts_long_strings() -> None:
    value = {
        "query": "x" * 200,
        "headers": {"Authorization": "Bearer abc", "X-Api-Key": "k", "accept": "json"},
        "nested": [{"password": "p", "cookie": "c", "privateKey": "z", "ok": 1}],
        "GITHUB_TOKEN": "t",
        "client_secret": "s",
        "credentials": {"user": "u"},
    }
    redacted = redact(value)
    assert isinstance(redacted, dict)
    assert redacted["query"] == "x" * 120 + "…"
    assert redacted["headers"] == {"Authorization": "***", "X-Api-Key": "***", "accept": "json"}
    assert redacted["nested"] == [{"password": "***", "cookie": "***", "privateKey": "***", "ok": 1}]
    assert redacted["GITHUB_TOKEN"] == redacted["client_secret"] == redacted["credentials"] == "***"
    assert value["GITHUB_TOKEN"] == "t"  # the input is not modified


def test_args_preview_is_redacted_and_bounded() -> None:
    preview = args_preview({"api_key": "sk-123", "items": ["word " * 30] * 10})
    assert len(preview) <= 300 and preview.endswith("…")
    assert "sk-123" not in preview and '"api_key":"***"' in preview
    assert args_preview(None) == "{}"


def test_redaction_covers_header_lists_more_key_names_and_secrets_inside_strings() -> None:
    value = {
        "headers": [{"name": "Authorization", "value": "Bearer sk-LEAK-3"}, {"name": "Accept", "value": "json"}],
        "env": [{"key": "GITHUB_TOKEN", "value": "t0k3n"}],
        "passphrase": "hunter2",
        "pwd": "p",
        "ssh_key": "k",
        "AWS_ACCESS_KEY": "a",
        "jwt": "j",
        "body": '{"password": "x", "user": "u"}',
        "repr": "{'api_key': 'zzz'}",
        "cut": '{"token": "abc',  # a truncated JSON string: masked to its end
        "url": "https://host/x?api_key=abc123&q=1",
        "curl": "curl -H 'Authorization: Bearer abcdef123456' https://host",
        "keys": "sk-proj-abcdefghijklmnopqrstuvwx ghp_abcdefghijklmnopqrstuvwxyz0123",
        "prose": "Basic arithmetic, the bearer of bad news",
    }
    assert redact(value) == {
        "headers": [{"name": "Authorization", "value": "***"}, {"name": "Accept", "value": "json"}],
        "env": [{"key": "GITHUB_TOKEN", "value": "***"}],
        "passphrase": "***",
        "pwd": "***",
        "ssh_key": "***",
        "AWS_ACCESS_KEY": "***",
        "jwt": "***",
        "body": '{"password": "***", "user": "u"}',
        "repr": "{'api_key': '***'}",
        "cut": '{"token": "***',
        "url": "https://host/x?api_key=***&q=1",
        "curl": "curl -H 'Authorization: Bearer ***' https://host",
        "keys": "*** ***",
        "prose": "Basic arithmetic, the bearer of bad news",
    }


def test_args_preview_masks_the_calls_secret_values_wherever_they_appear() -> None:
    preview = args_preview({"message": "bad token sk-LEAK-2", "token": "sk-LEAK-2", "n": "abc"})
    assert "sk-LEAK-2" not in preview and preview == '{"message":"bad token ***","token":"***","n":"abc"}'
    assert secret_values({"token": "abc", "auth": {"user": "bob1", "pass": ["hunter2"]}, "x": "keep"}) == {
        "bob1",
        "hunter2",
    }  # values under 4 chars are too ambiguous to search for in free text


@pytest.mark.parametrize(
    "arguments",
    [
        '{"text":"hi","api_key":"sk-LEAK-1"',  # truncated JSON: not decodable, rejected as bad_arguments
        '"{\\"api_key\\":\\"sk-LEAK-1\\"}"',  # double-encoded: decodes to a string
    ],
)
def test_args_preview_of_unparsed_arguments_shows_only_their_length(arguments: str) -> None:
    inner = call_tool_arguments({"server": "fake", "tool": "echo", "arguments": arguments})
    assert isinstance(inner, str)
    assert args_preview(inner) == f"<unparsed arguments, {len(inner)} chars>"


def test_scrub_text_masks_given_secrets_and_secret_shapes() -> None:
    assert scrub_text("rejected: bad token sk-LEAK-2 (sk-LEAK-2)", {"sk-LEAK-2"}) == "rejected: bad token *** (***)"
    assert scrub_text("input_value={'password': 'pw'}") == "input_value={'password': '***'}"
    url = "GET https://h/mcp?key=1&access_token=abc failed"
    assert scrub_text(url) == "GET https://h/mcp?key=1&access_token=*** failed"
    assert scrub_text("nothing secret here") == "nothing secret here"


# --------------------------------------------------------------------------- writer


def test_event_lines_carry_the_common_fields(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "events", profile="codex")
    log.emit("gateway_start", version="0.1.0", servers=["a"])
    log.set_client("claude-code", "2.1.0")
    log.emit("meta", tool="list_servers")
    log.close()

    assert log.path is not None and log.path.parent.parent == tmp_path / "events"
    assert log.path.name == f"{log.gw}.jsonl" and re.fullmatch(r"[0-9a-f]{32}", log.gw)
    first, second = read_lines(log.path)
    assert first["v"] == 1 and TS_RE.match(first["ts"]) and first["event"] == "gateway_start"
    assert first["gw"] == log.gw and isinstance(first["pid"], int)
    assert first["client"] is None and first["profile"] == "codex" and first["servers"] == ["a"]
    assert second["client"] == {"name": "claude-code", "version": "2.1.0"}
    assert log.path.parent.name == first["ts"][:10]  # the folder is the UTC date of the line


def test_each_gateway_writes_its_own_file(tmp_path: Path) -> None:
    a, b = EventLog(tmp_path), EventLog(tmp_path)
    for _ in range(3):
        a.emit("meta", tool="x")
        b.emit("meta", tool="y")
    assert a.path != b.path
    assert a.path is not None and b.path is not None
    assert [e["tool"] for e in read_lines(a.path)] == ["x"] * 3
    assert [e["tool"] for e in read_lines(b.path)] == ["y"] * 3


def test_a_process_crossing_utc_midnight_moves_to_the_new_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [datetime(2026, 12, 16, 23, 59, 59, 999000, tzinfo=UTC)]

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> FakeDatetime:  # type: ignore[override]
            return now[0]  # type: ignore[return-value]

    monkeypatch.setattr(events, "datetime", FakeDatetime)
    log = EventLog(tmp_path)
    log.emit("meta", tool="before")
    now[0] = datetime(2026, 12, 17, 0, 0, 0, 1000, tzinfo=UTC)
    log.emit("meta", tool="after")
    log.close()
    before = read_lines(tmp_path / "2026-12-16" / f"{log.gw}.jsonl")
    after = read_lines(tmp_path / "2026-12-17" / f"{log.gw}.jsonl")
    assert [e["ts"] for e in before] == ["2026-12-16T23:59:59.999Z"]
    assert [e["ts"] for e in after] == ["2026-12-17T00:00:00.001Z"]


def test_writing_never_raises(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    log = EventLog(blocker / "events")
    log.emit("meta", tool="x")
    log.emit("meta", tool="y")
    log.emit("meta", value=object())  # not JSON: stringified, still no exception
    assert sum("event log" in r.getMessage() for r in caplog.records if r.levelname == "WARNING") == 1


def test_disabled_log_writes_nothing(tmp_path: Path) -> None:
    log = EventLog.disabled()
    log.emit("meta", tool="x")
    assert not log.enabled and log.path is None


def test_record_call_fields(tmp_path: Path) -> None:
    log = EventLog(tmp_path)
    inner = {"code": "print(1)", "b": [1, 2.5, "ü"], "token": "secret-value"}
    trace = CallTrace("blender", "execute_blender_code", "call_tool", inner)
    ok = types.CallToolResult(
        content=[types.TextContent(text="done"), types.ImageContent(data="aGk=", mime_type="image/png")]
    )
    log.record_call(trace, duration_ms=42, cold_start=True, startup_ms=30, result=ok, error_kind=None, error=None)
    failed = types.CallToolResult(content=[types.TextContent(text="boom " * 200)], is_error=True)
    trace2 = CallTrace("blender", "look", "native", None)
    log.record_call(trace2, duration_ms=5, cold_start=False, startup_ms=None, result=failed, error_kind=None, error=None)
    trace3 = CallTrace("blender", "nope", "call_tool", {})
    log.record_call(
        trace3, duration_ms=1, cold_start=False, startup_ms=None, result=None, error_kind="unknown_tool", error="x"
    )
    assert log.path is not None
    call, upstream_error, gateway_error = read_lines(log.path)
    assert call["event"] == "call" and re.fullmatch(r"[0-9a-f]{32}", call["call_id"])
    assert call["server"] == "blender" and call["tool"] == "execute_blender_code" and call["mode"] == "call_tool"
    assert call["args_digest"] == args_digest(inner)
    assert call["args_bytes"] == len(json.dumps(inner, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())
    assert "secret-value" not in call["args_preview"] and TS_RE.match(call["started"])
    assert call["duration_ms"] == 42 and call["cold_start"] is True and call["startup_ms"] == 30
    assert call["is_error"] is False and call["error_kind"] is None and call["error"] is None
    assert call["result_bytes"] > 0 and call["content_types"] == ["text", "image"]
    assert upstream_error["is_error"] and upstream_error["error_kind"] == "upstream_error"
    assert len(upstream_error["error"]) == 500 and upstream_error["args_digest"] == "44136fa355b3678a"
    assert gateway_error["error_kind"] == "unknown_tool" and gateway_error["result_bytes"] == 0
    assert gateway_error["content_types"] == []


def test_record_call_scrubs_secrets_echoed_in_errors(tmp_path: Path) -> None:
    log = EventLog(tmp_path)
    inner = {"message": "bad token sk-LEAK-2", "token": "sk-LEAK-2"}
    rejected = "Server 'fake' rejected the call to 'fail': bad token sk-LEAK-2"
    log.record_call(
        CallTrace("fake", "fail", "call_tool", inner),
        duration_ms=1,
        cold_start=False,
        startup_ms=None,
        result=None,
        error_kind="rejected",
        error=rejected,
    )
    echoed = types.CallToolResult(
        content=[types.TextContent(text="1 validation error: input_value='sk-LEAK-2', Authorization: Bearer abcdefgh")],
        is_error=True,
    )
    log.record_call(
        CallTrace("fake", "echo", "call_tool", inner),
        duration_ms=1,
        cold_start=False,
        startup_ms=None,
        result=echoed,
        error_kind=None,
        error=None,
    )
    assert log.path is not None
    text = log.path.read_text(encoding="utf-8")
    assert "sk-LEAK-2" not in text and "abcdefgh" not in text
    first, second = read_lines(log.path)
    assert first["error"] == "Server 'fake' rejected the call to 'fail': bad token ***"
    assert second["error_kind"] == "upstream_error" and "input_value='***'" in second["error"]


def test_result_bytes_counts_utf8_bytes(tmp_path: Path) -> None:
    log = EventLog(tmp_path)
    result = types.CallToolResult(content=[types.TextContent(text="ü" * 100)])
    log.record_call(
        CallTrace("s", "t", "call_tool", {}),
        duration_ms=1,
        cold_start=False,
        startup_ms=None,
        result=result,
        error_kind=None,
        error=None,
    )
    assert log.path is not None
    expected = len(result.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8"))
    assert read_lines(log.path)[0]["result_bytes"] == expected == 279


def test_with_call_meta_merges_into_the_upstream_meta() -> None:
    result = types.CallToolResult(content=[], _meta={"upstream/key": 1})
    trace = CallTrace("s", "t", "call_tool", {})
    merged = with_call_meta(result, trace.result_meta(duration_ms=7, cold_start=False))
    assert merged.meta == {
        "upstream/key": 1,
        RESULT_META_KEY: {"call_id": trace.call_id, "server": "s", "tool": "t", "duration_ms": 7, "cold_start": False},
    }
    assert result.meta == {"upstream/key": 1}


def test_utc_timestamp_format() -> None:
    assert utc_timestamp(datetime(2026, 12, 16, 17, 21, 4, 123456, tzinfo=UTC)) == "2026-12-16T17:21:04.123Z"


# --------------------------------------------------------------------------- retention


def test_cleanup_removes_only_old_date_folders(tmp_path: Path) -> None:
    for name in ("2026-10-01", "2026-11-15", "2026-11-16", "2026-12-16", "notes", "2026-13-01"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "x.jsonl").write_text("{}\n", encoding="utf-8")
    removed = cleanup_events(tmp_path, 30, today=date(2026, 12, 16))
    assert removed == ["2026-10-01", "2026-11-15"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-11-16", "2026-12-16", "2026-13-01", "notes"]
    assert cleanup_events(tmp_path, 0, today=date(2030, 1, 1)) == []  # 0 keeps everything
    assert cleanup_events(tmp_path / "missing", 30) == []


# --------------------------------------------------------------------------- reading


def test_reader_polls_incrementally_and_waits_for_complete_lines(tmp_path: Path) -> None:
    a, b = EventLog(tmp_path), EventLog(tmp_path)
    a.emit("upstream_start", server="github")
    b.emit("call", server="blender", tool="look")
    reader = EventReader(tmp_path)
    assert sorted(e["event"] for e in reader.poll()) == ["call", "upstream_start"]  # same ms: any order
    assert reader.poll() == []
    assert b.path is not None
    with b.path.open("ab") as fh:
        fh.write(b'{"v":1,"ts":"2026-12-16T00:00:00.000Z","event":"par')
    a.emit("upstream_stop", server="github")
    assert [e["event"] for e in reader.poll()] == ["upstream_stop"]
    with b.path.open("ab") as fh:
        fh.write(b'tial"}\n')
    assert [e["event"] for e in reader.poll()] == ["partial"]


def test_reader_filters_by_server_and_time(tmp_path: Path) -> None:
    log = EventLog(tmp_path)
    log.emit("call", server="a")
    log.emit("call", server="b")
    assert [e["server"] for e in EventReader(tmp_path, server="b").poll()] == ["b"]
    future = datetime(2999, 1, 1, tzinfo=UTC)
    assert EventReader(tmp_path, since=future).poll() == []
    assert len(EventReader(tmp_path, since=datetime(2000, 1, 1, tzinfo=UTC)).poll()) == 2


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            {"event": "call", "server": "gh", "tool": "create_issue", "duration_ms": 1234, "cold_start": True,
             "startup_ms": 800, "is_error": True, "error_kind": "timeout", "error": "took too long\nmore",
             "args_preview": "{}"},
            ["gh.create_issue 1.2s", "cold start 0.8s", "ERROR timeout: took too long"],
        ),
        (
            {"event": "meta", "tool": "search_tools", "query": "pr", "result_count": 3, "duration_ms": 4},
            ["search_tools 'pr' -> 3"],
        ),
        (
            {"event": "upstream_start", "server": "gh", "reason": "call", "startup_ms": 1500, "tool_count": 9},
            ["gh started for call in 1.5s, 9 tools"],
        ),
        ({"event": "upstream_stop", "server": "gh", "reason": "idle", "uptime_s": 600.0, "calls": 2}, ["(idle)"]),
        ({"event": "tools_changed", "server": "colab", "added": ["run"], "removed": ["old"], "tool_count": 5},
         ["+run -old"]),
        ({"event": "upstream_start_failed", "server": "x", "startup_ms": 10, "error": "boom"}, ["FAILED", "boom"]),
        ({"event": "gateway_start", "version": "0.1.0", "expose": "discovery", "servers": ["a"]}, ["1 servers"]),
        ({"event": "gateway_stop", "uptime_s": 5, "calls": 1}, ["1 calls"]),
    ],
)  # fmt: skip
def test_format_event(event: dict[str, Any], expected: list[str]) -> None:
    line = format_event({"ts": "2026-12-16T17:21:04.123Z", "client": {"name": "claude-code"}, **event})
    assert "claude-code" in line and event["event"] in line
    for part in expected:
        assert part in line
