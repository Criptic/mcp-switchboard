"""Skills over MCP (io.modelcontextprotocol/skills): synthesized, local and passed-through upstream skills."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import mcp_types as types
import pytest
import tomlkit
from mcp import Client
from mcp.shared.exceptions import MCPError
from pydantic import TypeAdapter

from mcp_switchboard.catalog import Catalog, ToolEntry
from mcp_switchboard.config import Config, load_config
from mcp_switchboard.events import EventLog, format_event
from mcp_switchboard.gateway import Gateway
from mcp_switchboard.skills import (
    EXTENSION,
    MAX_DESCRIPTION,
    MAX_UPSTREAM_BYTES,
    META_UPSTREAM,
    SKILL_TTL_MS,
    LocalSkills,
    SkillError,
    SkillIndex,
    build_index,
    check_upstream_entry,
    gateway_uri,
    normalize_name,
    parse_frontmatter,
    usable_upstream_skills,
)
from mcp_switchboard import upstream as upstream_module
from mcp_switchboard.upstream import UpstreamManager

from .conftest import FakeServerCmd

pytestmark = pytest.mark.anyio

RAW: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])
RawRequest = types.Request[dict[str, Any] | None, str]


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def texts(result: types.CallToolResult) -> list[str]:
    return [b.text for b in result.content if isinstance(b, types.TextContent)]


def json_of(result: types.CallToolResult) -> Any:
    assert not result.is_error, texts(result)
    return json.loads(texts(result)[0])


def spawned(marker: Path) -> list[str]:
    return marker.read_text(encoding="utf-8").splitlines() if marker.exists() else []


@pytest.fixture
def marker(tmp_path: Path) -> Path:
    return tmp_path / "marker.txt"


@pytest.fixture
def table(fake_server_cmd: FakeServerCmd, marker: Path) -> Callable[..., dict[str, Any]]:
    def build(name: str = "fake", *, fake: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        command, args = fake_server_cmd(name, marker_file=marker, **(fake or {}))
        return {"description": f"Fake {name}: echo text, add numbers", "command": command, "args": args, **extra}

    return build


def write_config(tmp_path: Path, servers: dict[str, Any], settings: dict[str, Any] | None = None) -> Config:
    """Generated skills are on here (most tests use them); ``test_generated_skills_are_opt_in`` covers the default."""
    data: dict[str, Any] = {"settings": {"generate_skills": True, **(settings or {})}}
    data["servers"] = servers
    path = tmp_path / "config.toml"
    path.write_text(tomlkit.dumps(data), encoding="utf-8")
    return load_config(path)


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    return Catalog(tmp_path / "cache" / "catalog.json")


@dataclass
class Session:
    client: Client
    manager: UpstreamManager
    gateway: Gateway
    events: EventLog

    async def raw(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.client.session.send_request(RawRequest(method=method, params=params), RAW)

    async def all_skills(self) -> list[dict[str, Any]]:
        skills: list[dict[str, Any]] = []
        cursor = None
        while True:
            page = await self.raw("skills/list", {"cursor": cursor} if cursor else None)
            skills += page["skills"]
            cursor = page.get("nextCursor")
            if not cursor:
                return skills

    def logged(self, event: str) -> list[dict[str, Any]]:
        path = self.events.path
        if path is None or not path.exists():
            return []
        return [e for line in path.read_text(encoding="utf-8").splitlines() if (e := json.loads(line))["event"] == event]


@pytest.fixture
def connect(tmp_path: Path, catalog: Catalog) -> Callable[..., Any]:
    @asynccontextmanager
    async def opener(config: Config, *, mode: str = "auto") -> AsyncIterator[Session]:
        events = EventLog(tmp_path / "events")
        async with UpstreamManager(config, catalog, log_dir=tmp_path / "logs", events=events) as manager:
            gateway = Gateway(config, manager, catalog, events=events)
            async with Client(gateway.server, mode=mode) as client:
                yield Session(client, manager, gateway, events)

    return opener


async def index_upstream(config: Config, catalog: Catalog, tmp_path: Path, server: str) -> None:
    """What ``mcp-switchboard index`` does: start the server once, list it, stop it."""
    async with UpstreamManager(config, catalog, log_dir=tmp_path / "logs") as manager:
        await manager.list_tools(server, refresh=True, reason="index")


def cache_tools(catalog: Catalog, config: Config, name: str, tools: list[str], instructions: str | None = None) -> None:
    entries = [ToolEntry(name, t, f"The {t} tool. More text here.", {"type": "object"}) for t in tools]
    catalog.update(name, config.servers[name].fingerprint(), entries, instructions=instructions)


def write_skill(base: Path, folder: str, frontmatter: str, files: dict[str, bytes] | None = None) -> Path:
    path = base / folder
    path.mkdir(parents=True)
    (path / "SKILL.md").write_bytes(f"---\n{frontmatter}\n---\n\n# {folder}\n".encode())
    for rel, data in (files or {}).items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return path


# --------------------------------------------------------------------------- unit helpers


def test_names_uris_and_frontmatter() -> None:
    assert normalize_name("My_Server.v2") == "my-server-v2"
    assert normalize_name("--a--b--") == "a-b"
    assert normalize_name("___") is None
    assert len(normalize_name("x" * 100) or "") == 64
    assert gateway_uri("srv", "skill://acme/refunds/SKILL.md") == "skill://srv/acme/refunds/SKILL.md"
    assert gateway_uri("srv", "github://o/r/x/SKILL.md") == "skill://srv/_github/o/r/x/SKILL.md"
    assert gateway_uri("srv", "nonsense") is None
    fm = parse_frontmatter(
        "---\nname: a\ndescription: \"Use when: x\"\nlicense: MIT\nmetadata:\n  team: ops\n"
        "  version: 2\nallowed-tools:\n  - Read\n  - Bash\n---\nbody"
    )
    assert fm == {
        "name": "a",
        "description": "Use when: x",
        "license": "MIT",
        "metadata": {"team": "ops", "version": 2},
        "allowed-tools": ["Read", "Bash"],
    }


# --------------------------------------------------------------------------- negotiation


async def test_capability_only_on_modern_connections(tmp_path: Path, table: Any, connect: Any) -> None:
    config = write_config(tmp_path, {"fake": table()})
    async with connect(config, mode="auto") as s:
        assert s.client.protocol_version == "2026-07-28"
        caps = s.client.server_capabilities
        assert caps.extensions == {EXTENSION: {}}
        assert caps.resources is not None and not caps.resources.subscribe and not caps.resources.list_changed
    async with connect(config, mode="legacy") as s:
        caps = s.client.server_capabilities
        assert caps.extensions is None and caps.resources is None  # handshake era: exactly as before
        assert caps.tools is not None


async def test_serve_skills_false(tmp_path: Path, table: Any, connect: Any) -> None:
    config = write_config(tmp_path, {"fake": table()}, {"serve_skills": False})
    async with connect(config) as s:
        caps = s.client.server_capabilities
        assert caps.extensions is None and caps.resources is None
        with pytest.raises(MCPError) as err:
            await s.raw("skills/list")
        assert err.value.error.code == types.METHOD_NOT_FOUND
        with pytest.raises(MCPError) as err:
            await s.raw("resources/list")
        assert err.value.error.code == types.METHOD_NOT_FOUND  # as before skills existed


# --------------------------------------------------------------------------- feature A


async def test_synthesized_skills_from_cache_without_starting(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog, marker: Path
) -> None:
    config = write_config(
        tmp_path,
        {"fake": table(), "Other_Srv": table("other", description=""), "quiet": table("quiet", skill=False)},
    )
    cache_tools(catalog, config, "fake", ["echo", "add"], instructions="Always ask before adding.")
    async with connect(config) as s:
        page = await s.raw("skills/list")
        assert page["resultType"] == "complete" and page["ttlMs"] == SKILL_TTL_MS and page["cacheScope"] == "private"
        by_name = {e["frontmatter"]["name"]: e for e in page["skills"]}
        assert set(by_name) == {"fake", "other-srv"}  # quiet: skill = false
        fake = by_name["fake"]
        assert fake["uri"] == "skill://switchboard/fake/SKILL.md"
        assert fake["frontmatter"]["description"].startswith("Use when a task involves fake")
        assert fake["_meta"][META_UPSTREAM] == "fake"
        read = await s.client.read_resource(fake["uri"])
        text = read.contents[0].text  # type: ignore[union-attr]
        assert sha(text.encode()) == fake["resources"][0]["digest"] and len(text.encode()) == fake["resources"][0]["size"]
        assert parse_frontmatter(text) == fake["frontmatter"]
        assert 'describe_tools(server="fake"' in text and 'call_tool(server="fake"' in text
        assert "- `echo`: The echo tool." in text and "Always ask before adding." in text
        other = (await s.client.read_resource(by_name["other-srv"]["uri"])).contents[0].text  # type: ignore[union-attr]
        assert "Not indexed yet" in other
        assert s.logged("skills_list")[0]["sources"] == {"synthesized": 2}
        assert s.logged("skill_read")[0]["source"] == "synthesized"
    assert spawned(marker) == []  # nothing was started


@pytest.mark.parametrize(
    ("setting", "expected"),
    [(None, ["on"]), (False, ["on"]), (True, ["on", "plain"])],
)
def test_generated_skills_are_opt_in(
    tmp_path: Path, table: Any, catalog: Catalog, setting: bool | None, expected: list[str]
) -> None:
    write_skill(tmp_path / "skills", "mine", "name: mine\ndescription: d")
    settings: dict[str, Any] = {"skill_dirs": [str(tmp_path / "skills")]}
    if setting is not None:
        settings["generate_skills"] = setting
    servers = {"plain": table(), "on": table("on", skill=True), "off": table("off", skill=False)}
    path = tmp_path / "opt-in.toml"
    path.write_text(tomlkit.dumps({"settings": settings, "servers": servers}), encoding="utf-8")
    index = build_index(load_config(path), catalog, LocalSkills())
    generated = [r.entry["frontmatter"]["name"] for r in index.records if r.source == "synthesized"]
    assert sorted(generated) == expected
    assert local_uris(index) == ["skill://switchboard-local/mine/SKILL.md"]  # your own are always served


async def test_skill_dirs_served_verbatim_and_invalid_ones_skipped(
    tmp_path: Path, table: Any, connect: Any, marker: Path
) -> None:
    base = tmp_path / "skills"
    png = bytes(range(256))
    write_skill(
        base,
        "pdf-tools",
        "name: pdf-tools\ndescription: Use when handling PDFs.\nlicense: MIT",
        {"references/forms.md": b"Fill forms.\r\n", "assets/logo.bin": png, ".hidden": b"x"},
    )
    write_skill(base, "wrong-folder", "name: other-name\ndescription: mismatched name")
    write_skill(base, "no-desc", "name: no-desc")
    write_skill(base, "Bad_Name", "name: Bad_Name\ndescription: invalid characters")
    write_skill(base, "too-big", "name: too-big\ndescription: too many files", {f"f{i}.txt": b"x" for i in range(512)})
    (base / "not-a-skill").mkdir()
    config = write_config(tmp_path, {"fake": table()}, {"skill_dirs": ["skills"]})  # relative to config.toml
    async with connect(config) as s:
        skills = [e for e in await s.all_skills() if e["_meta"].get("dev.mcp-switchboard/source") == "local"]
        assert [e["frontmatter"] for e in skills] == [
            {"name": "pdf-tools", "description": "Use when handling PDFs.", "license": "MIT"}
        ]
        entry = skills[0]
        root = "skill://switchboard-local/pdf-tools"
        assert entry["uri"] == f"{root}/SKILL.md"
        uris = [r["uri"] for r in entry["resources"]]
        assert uris == [f"{root}/SKILL.md", f"{root}/assets/logo.bin", f"{root}/references/forms.md"]
        for res in entry["resources"]:
            content = (await s.client.read_resource(res["uri"])).contents[0]
            data = (
                content.text.encode()
                if isinstance(content, types.TextResourceContents)
                else base64.b64decode(content.blob)
            )
            assert sha(data) == res["digest"] and len(data) == res["size"]
        logo = (await s.client.read_resource(f"{root}/assets/logo.bin")).contents[0]
        assert isinstance(logo, types.BlobResourceContents)
        forms = (await s.client.read_resource(f"{root}/references/forms.md")).contents[0]
        assert forms.mime_type == "text/markdown" and forms.text == "Fill forms.\r\n"  # type: ignore[union-attr]
        with pytest.raises(MCPError) as err:
            await s.client.read_resource(f"{root}/.hidden")
        assert err.value.error.code == types.INVALID_PARAMS
    assert spawned(marker) == []


# --------------------------------------------------------------------------- feature B


async def test_upstream_skills_cached_rewritten_and_read_lazily(
    tmp_path: Path, table: Any, connect: Any, catalog: Catalog, marker: Path
) -> None:
    config = write_config(tmp_path, {"up": table("up", fake={"skills": True, "skill_page_size": 1})})
    await index_upstream(config, catalog, tmp_path, "up")
    cached = catalog.get("up")
    assert cached is not None and [s["frontmatter"]["name"] for s in cached.skills or []] == ["demo", "gen", "live"]
    assert len(spawned(marker)) == 1

    async with connect(config) as s:
        s.gateway.skills_page_size = 2
        first = await s.raw("skills/list")
        assert len(first["skills"]) == 2 and first["nextCursor"] == "2"
        skills = await s.all_skills()
        assert len(spawned(marker)) == 1  # listing never starts the upstream
        upstream = {e["frontmatter"]["name"]: e for e in skills if e["_meta"].get(META_UPSTREAM) == "up"}
        demo = upstream["demo"]
        assert demo["uri"] == "skill://up/fake/demo/SKILL.md"
        assert demo["frontmatter"] == {"name": "demo", "description": "Use when testing pass-through skills.", "license": "MIT"}
        assert demo["_meta"]["example.org/kept"] is True and demo["_meta"]["dev.mcp-switchboard/source"] == "upstream"
        original = {r["uri"]: r for r in cached.skills[0]["resources"]}  # type: ignore[index]
        for res in demo["resources"]:
            assert res["uri"].startswith("skill://up/fake/demo/")
            source = original[res["uri"].replace("skill://up/", "skill://", 1)]
            assert (res["digest"], res["size"]) == (source["digest"], source["size"])
        assert upstream["gen"]["uri"] == "skill://up/_repo/fake/tools/gen/SKILL.md"
        assert upstream["live"]["resources"] == "dynamic"

        listing = json_of(await s.client.call_tool("list_servers", {}))
        assert listing["servers"][0]["skills"] == 3
        assert len(spawned(marker)) == 1

        extra_uri = "skill://up/fake/demo/references/extra.md"
        read = await s.client.read_resource(extra_uri)
        assert len(spawned(marker)) == 2  # started lazily, for the read
        content = read.contents[0]
        assert content.uri == extra_uri and content.text == "The second half is OMEGA-9.\n"  # type: ignore[union-attr]
        extra = next(r for r in demo["resources"] if r["uri"] == extra_uri)
        assert sha(content.text.encode()) == extra["digest"]  # type: ignore[union-attr]
        gen = await s.client.read_resource("skill://up/_repo/fake/tools/gen/SKILL.md")
        assert gen.contents[0].uri == "skill://up/_repo/fake/tools/gen/SKILL.md"
        dynamic = await s.client.read_resource("skill://up/fake/live/now.md")  # unlisted file of a dynamic skill
        assert dynamic.contents[0].text == "generated now.md\n"  # type: ignore[union-attr]

        got = await s.raw("skills/get", {"uri": demo["uri"]})
        assert got["skill"]["uri"] == demo["uri"] and got["ttlMs"] == SKILL_TTL_MS
        with pytest.raises(MCPError) as err:
            await s.raw("skills/get", {"uri": "skill://up/fake/nope/SKILL.md"})
        assert err.value.error.code == types.INVALID_PARAMS
        with pytest.raises(MCPError) as err:
            await s.client.read_resource("skill://nowhere/x/SKILL.md")
        assert err.value.error.code == types.INVALID_PARAMS

        # clients without native skills: the meta-tools reach the same files
        via_tool = await s.client.call_tool("read_resource", {"server": "up", "uri": extra_uri})
        assert texts(via_tool) == ["The second half is OMEGA-9.\n"]
        own = await s.client.call_tool("read_resource", {"server": "switchboard", "uri": "skill://switchboard/up/SKILL.md"})
        assert "call_tool(server=\"up\"" in texts(own)[0]
        resources = json_of(await s.client.call_tool("list_resources", {"server": "up"}))
        assert [k["name"] for k in resources["skills"]] == ["demo", "gen", "live"]

        reads = s.logged("skill_read")
        assert reads[0]["server"] == "up" and reads[0]["cold_start"] is True and reads[0]["source"] == "upstream"
        assert reads[0]["upstream_uri"] == "skill://fake/demo/references/extra.md"
        assert reads[1]["cold_start"] is False
        assert any(e["via"] == "read_resource" for e in reads)
        assert s.logged("upstream_start")[0]["reason"] == "skill"
        assert s.logged("skill_get")[0]["live"] is True  # upstream was running: refreshed live
        assert "up skill://up/fake/demo/references/extra.md (cold start)" in format_event(reads[0])
        assert s.logged("skills_list")[0]["upstreams"] == ["up"]


async def test_legacy_client_sees_no_change(tmp_path: Path, table: Any, connect: Any, catalog: Catalog) -> None:
    config = write_config(tmp_path, {"up": table("up", fake={"skills": True})})
    async with connect(config, mode="legacy") as s:
        tools = {t.name for t in (await s.client.list_tools()).tools}
        assert tools == {"list_servers", "search_tools", "describe_tools", "call_tool", "get_result",
                         "list_resources", "read_resource", "get_prompt"}  # fmt: skip
        assert "skills" not in json_of(await s.client.call_tool("list_servers", {}))["servers"][0]
        # nothing is advertised to handshake-era clients, so nothing answers either (as in 0.4.0)
        for method, params in (
            ("skills/list", None),
            ("skills/get", {"uri": "skill://switchboard/up/SKILL.md"}),
            ("resources/list", None),
            ("resources/templates/list", None),
            ("resources/read", {"uri": "skill://switchboard/up/SKILL.md"}),
        ):
            with pytest.raises(MCPError) as err:
                await s.raw(method, params)
            assert err.value.error.code == types.METHOD_NOT_FOUND, method
        own = await s.client.call_tool("read_resource", {"server": "switchboard", "uri": "skill://switchboard/up/SKILL.md"})
        assert "call_tool(server=\"up\"" in texts(own)[0]  # the meta-tool still reaches them


async def test_unknown_cursor_and_events_formatting(tmp_path: Path, table: Any, connect: Any) -> None:
    config = write_config(tmp_path, {"fake": table()})
    async with connect(config) as s:
        with pytest.raises(MCPError) as err:
            await s.raw("skills/list", {"cursor": "bogus"})
        assert err.value.error.code == types.INVALID_PARAMS
        await s.raw("skills/list")
        line = format_event(s.logged("skills_list")[0])
        assert "1/1 skills page 1 (synthesized 1)" in line


# --------------------------------------------------------------------------- frontmatter as hosts parse it


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        ('license: "MIT" # spdx', {"license": "MIT"}),
        ("version: 2 # c", {"version": 2}),
        ("metadata:\n  a:\n    b: 1\n  c: 2", {"metadata": {"a": {"b": 1}, "c": 2}}),
        ("metadata:\n  - name: q", {"metadata": [{"name": "q"}]}),
        ("allowed-tools: [Read, Bash]", {"allowed-tools": ["Read", "Bash"]}),
        ("allowed-tools:\n- Read\n- Bash", {"allowed-tools": ["Read", "Bash"]}),
        ("notes: >\n  folded\n  text\nmore: |\n  a\n  b", {"notes": "folded text\n", "more": "a\nb"}),
        ("notes: wrapped\n  onto a second line", {"notes": "wrapped onto a second line"}),
        ('"license": MIT', {"license": "MIT"}),
        ("codename: nan", {"codename": "nan"}),
        # YAML 1.2 scalars: no 1.1 booleans, timestamps or octal numbers
        ("a: yes\nb: on\nc: 2026-01-02\nd: 1.5\ne: ~\nf: true", {"a": "yes", "b": "on", "c": "2026-01-02", "d": 1.5, "e": None, "f": True}),
        ("a: 010\nb:", {"a": 10, "b": None}),
    ],
)  # fmt: skip
def test_frontmatter_is_real_yaml(block: str, expected: dict[str, Any]) -> None:
    text = f"\ufeff---\r\nname: a\r\ndescription: d\r\n{block}\n---\nbody"
    assert parse_frontmatter(text) == {"name": "a", "description": "d", **expected}


@pytest.mark.parametrize(
    "line",
    ['x: "Foo" or "bar"', 'x: "\\ud800"', "x: &r [*r]", "x: !!timestamp 2026-01-01", "x: !!python/name:os.system", "x: [1",
     "x: !!float .nan"],
)  # fmt: skip
def test_unusable_frontmatter_raises_skill_error(line: str) -> None:
    with pytest.raises(SkillError):
        parse_frontmatter(f"---\nname: a\ndescription: d\n{line}\n---\n")
    with pytest.raises(SkillError):
        parse_frontmatter(f"---\nname: a\ndescription: {'d' * (MAX_DESCRIPTION + 1)}\n---\n")


# --------------------------------------------------------------------------- one bad skill never hurts the others


def local_index(tmp_path: Path, table: Any, catalog: Catalog, *dirs: Path) -> SkillIndex:
    config = write_config(tmp_path, {"fake": table()}, {"skill_dirs": [str(d) for d in dirs]})
    return build_index(config, catalog, LocalSkills())


def local_uris(index: SkillIndex) -> list[str]:
    return [r.entry["uri"] for r in index.records if r.source == "local"]


def test_bad_local_skills_are_left_out(
    tmp_path: Path, table: Any, catalog: Catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, locked = tmp_path / "skills", tmp_path / "locked"
    write_skill(base, "bad-quotes", 'name: bad-quotes\ndescription: "Foo" or "bar"')
    write_skill(base, "bad-key", "name: bad-key\ndescription: d\n? [a, b]\n: c")
    write_skill(base, "good", "name: good\ndescription: d")
    lower = write_skill(base, "lower", "name: lower\ndescription: d")
    (lower / "SKILL.md").rename(lower / "tmp")
    (lower / "tmp").rename(lower / "skill.md")  # found as SKILL.md on Windows/macOS, but not readable as such
    write_skill(locked, "unseen", "name: unseen\ndescription: d")
    iterdir = Path.iterdir

    def guarded(self: Path) -> Any:
        if self == locked:
            raise PermissionError(13, "Permission denied", str(self))
        return iterdir(self)

    monkeypatch.setattr(Path, "iterdir", guarded)
    index = local_index(tmp_path, table, catalog, locked, base)
    assert local_uris(index) == ["skill://switchboard-local/good/SKILL.md"]
    assert index.skill("skill://switchboard/fake/SKILL.md") is not None


def test_unresolvable_skill_dirs_are_skipped(tmp_path: Path, table: Any, catalog: Catalog) -> None:
    write_skill(tmp_path / "skills", "good", "name: good\ndescription: d")
    config = write_config(tmp_path, {"fake": table()}, {"skill_dirs": ["~no-such-user-x/skills", str(tmp_path / "skills")]})
    index = build_index(config, catalog, LocalSkills())
    assert local_uris(index) == ["skill://switchboard-local/good/SKILL.md"]
    assert index.skill("skill://switchboard/fake/SKILL.md") is not None
    assert LocalSkills().scan([Path("nul\0dir")]) == []


@pytest.mark.parametrize(
    "uri",
    ["/../../switchboard://up/SKILL.md", "skill://../switchboard/evil/SKILL.md", "x://a/%2e%2e/b/SKILL.md", "a b://c/SKILL.md"],
)
def test_no_upstream_uri_leaves_its_namespace(uri: str) -> None:
    assert gateway_uri("up", uri) is None
    entry = {"uri": uri, "frontmatter": {"name": uri.split("/")[-2], "description": "d"}, "resources": "dynamic"}
    assert check_upstream_entry(entry) is not None


def test_local_file_names_are_percent_encoded(tmp_path: Path, table: Any, catalog: Catalog) -> None:
    files = {"a b.md": b"1", "c#1.md": b"2", "50%25.md": b"3", "ref/plain+x.md": b"4", "ü.md": b"5"}
    folder = write_skill(tmp_path / "skills", "odd", "name: odd\ndescription: d", files)
    index = local_index(tmp_path, table, catalog, tmp_path / "skills")
    root = "skill://switchboard-local/odd/"
    paths = {
        uri.removeprefix(root): source.path.relative_to(folder).as_posix()  # type: ignore[union-attr]
        for uri, source in index.files.items()
        if uri.startswith(root)
    }
    assert paths == {
        "SKILL.md": "SKILL.md", "a%20b.md": "a b.md", "c%231.md": "c#1.md", "50%2525.md": "50%25.md",
        "ref/plain+x.md": "ref/plain+x.md", "%C3%BC.md": "ü.md",
    }  # fmt: skip


async def test_unreadable_local_file_does_not_reveal_its_path(
    tmp_path: Path, table: Any, connect: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_skill(tmp_path / "skills", "good", "name: good\ndescription: d")
    config = write_config(tmp_path, {"fake": table()}, {"skill_dirs": ["skills"]})
    async with connect(config) as s:
        index = s.gateway._skill_index()  # listed while it was readable
        monkeypatch.setattr(s.gateway, "_skill_index", lambda: index)

        def broken(self: Path) -> bytes:
            raise PermissionError(13, "Permission denied", str(self))

        monkeypatch.setattr(Path, "read_bytes", broken)
        with pytest.raises(MCPError) as err:
            await s.client.read_resource("skill://switchboard-local/good/SKILL.md")
        assert err.value.error.message == "Cannot read skill://switchboard-local/good/SKILL.md"
        assert str(tmp_path) not in json.dumps(s.logged("skill_read"))


def test_synthesized_names_and_descriptions(tmp_path: Path, table: Any, catalog: Catalog) -> None:
    long = "x" * 40
    config = write_config(
        tmp_path,
        {n: table(n, description="") for n in ("my_srv", "My-Srv", "my-srv", "___", long)},
    )
    cache_tools(catalog, config, long, ["odd\u2028name\x07 \u0085x", "ok"])
    index = build_index(config, catalog, LocalSkills())
    names = {r.server: r.entry["frontmatter"]["name"] for r in index.records}
    assert names == {"my_srv": "my-srv-2", "My-Srv": "my-srv-3", "my-srv": "my-srv", "___": "server", long: long}
    entry = index.skill(f"skill://switchboard/{long}/SKILL.md")
    assert entry is not None and "(odd name x, ok)" in entry.entry["frontmatter"]["description"]


# --------------------------------------------------------------------------- upstream entries: validation


def entry(root: str = "skill://a", *, files: tuple[str, ...] = ("SKILL.md",), **changes: Any) -> dict[str, Any]:
    resources = [{"uri": f"{root}/{f}", "digest": sha(f.encode()), "size": 1} for f in files]
    fields = {"name": root.rsplit("/", 1)[1], "description": "d"}
    return {"uri": f"{root}/SKILL.md", "frontmatter": fields, "resources": resources, **changes}


def test_upstream_entries_breaking_the_spec_are_refused() -> None:
    assert check_upstream_entry(entry()) is None
    assert check_upstream_entry(entry("skill://p/a", files=("SKILL.md", "b/SKILL.md"), _meta=None)) is None
    assert check_upstream_entry(entry(resources="dynamic")) is None
    good = entry()["resources"][0]
    bad: list[Any] = [
        "text",
        entry(uri=5),
        entry("skill://x/.."),
        entry("skill://x/../a"),
        entry("skill://x/%2e%2e/a"),
        entry("skill://Bad Name"),
        entry(frontmatter="name: a"),
        entry(frontmatter=["a"]),
        entry(frontmatter={"name": "a"}),
        entry(frontmatter={"name": "a\n", "description": "d"}),
        entry(frontmatter={"name": "a", "description": "d" * (MAX_DESCRIPTION + 1)}),
        entry(_meta="oops"),
        entry(_meta=["x"]),
        entry(resources=None),
        entry(resources=[]),
        entry(resources=["x"]),
        entry(files=("b.md",)),
        entry(files=("SKILL.md", "SKILL.md")),
        entry(files=("SKILL.md", "../b/x.md")),
        entry(files=("SKILL.md", "x%5c..%5cy")),
        entry(resources=[good, {**good, "uri": "file:///etc/passwd"}]),
        entry(resources=[{**good, "size": True}]),
        entry(resources=[{**good, "size": -1}]),
        entry(resources=[{**good, "size": 2**30}]),
        entry(resources=[{**good, "digest": good["digest"] + "\n"}]),
        entry(files=("SKILL.md", *(f"f{i}" for i in range(512)))),
    ]
    for item in bad:
        assert check_upstream_entry(item) is not None, item
    assert usable_upstream_skills("up", [*bad, entry()]) == [entry()]


def test_upstream_skills_are_capped() -> None:
    many = [entry(f"skill://s{i}") for i in range(600)]
    assert usable_upstream_skills("up", many) == many[:500]
    big = [entry(f"skill://s{i}", _meta={"x": "y" * 200_000}) for i in range(50)]
    kept = usable_upstream_skills("up", big)
    assert 0 < len(kept) < 50 and len(json.dumps(kept)) <= MAX_UPSTREAM_BYTES + 100


def cache_skills(catalog: Catalog, config: Config, name: str, skills: list[Any]) -> None:
    cache_tools(catalog, config, name, ["echo"])
    catalog.update_skills(name, config.servers[name].fingerprint(), lambda _old: skills)


def test_bad_cached_entry_does_not_break_the_index(tmp_path: Path, table: Any, catalog: Catalog) -> None:
    config = write_config(tmp_path, {"bad": table("bad"), "good": table("good")})
    cache_skills(catalog, config, "bad", [entry("skill://x", _meta="oops"), "text"])
    cache_skills(catalog, config, "good", [entry("skill://y")])
    index = build_index(config, catalog, LocalSkills())
    assert [r.entry["uri"] for r in index.records] == [
        "skill://switchboard/bad/SKILL.md", "skill://switchboard/good/SKILL.md", "skill://good/y/SKILL.md",
    ]  # fmt: skip


@pytest.mark.parametrize("nested_first", [False, True])
def test_nested_skills_are_both_served(tmp_path: Path, table: Any, catalog: Catalog, nested_first: bool) -> None:
    outer = entry("skill://outer", files=("SKILL.md", "inner/SKILL.md", "inner/x.md"))
    inner = entry("skill://outer/inner", files=("SKILL.md", "x.md"))
    config = write_config(tmp_path, {"up": table("up")})
    cache_skills(catalog, config, "up", [inner, outer, outer] if nested_first else [outer, inner, outer])
    index = build_index(config, catalog, LocalSkills())
    served = [r.entry["uri"] for r in index.records if r.source == "upstream"]
    assert sorted(served) == ["skill://up/outer/SKILL.md", "skill://up/outer/inner/SKILL.md"]
    assert index.resolve("skill://up/outer/inner/x.md").uri == "skill://outer/inner/x.md"  # type: ignore[union-attr]


async def test_servers_named_like_the_gateway(tmp_path: Path, table: Any, connect: Any, catalog: Catalog) -> None:
    servers = {n: table(n, fake={"resources": True}) for n in ("switchboard", "Switchboard-Local")}
    config = write_config(tmp_path, servers)
    for name in servers:
        cache_skills(catalog, config, name, [entry("skill://ok")])
    async with connect(config) as s:
        assert {e["_meta"]["dev.mcp-switchboard/source"] for e in await s.all_skills()} == {"synthesized"}
        read = await s.client.call_tool("read_resource", {"server": "switchboard", "uri": "mem://readme"})
        assert texts(read) == ["Hello from the fake server."]
    config = write_config(tmp_path, {"up": table("up")})
    async with connect(config) as s:
        read = await s.client.call_tool("read_resource", {"server": "switchboard", "uri": "mem://readme"})
        assert read.is_error and "Unknown switchboard skill URI" in texts(read)[0]


# --------------------------------------------------------------------------- upstreams that misbehave or change


@dataclass
class Scripted:
    """An upstream ``up`` whose skills are changed through the fake server's --skill-script file."""

    path: Path
    config: Config

    def set(self, **script: Any) -> None:
        self.path.write_text(json.dumps(script), encoding="utf-8")


@pytest.fixture
def scripted(tmp_path: Path, table: Any) -> Scripted:
    path = tmp_path / "script.json"
    fake = {"skills": True, "skill_script": path, "tools": ["echo", "grow"]}
    return Scripted(path, write_config(tmp_path, {"up": table("up", fake=fake, dynamic_tools=True, startup_timeout=60)}))


async def echo(s: Session) -> list[str]:
    result = await s.client.call_tool("call_tool", {"server": "up", "tool": "echo", "arguments": {"text": "hi"}})
    assert not result.is_error, texts(result)
    return texts(result)


async def test_malformed_upstream_skills_do_not_stop_the_tools(scripted: Scripted, connect: Any) -> None:
    good = entry("skill://ok")
    scripted.set(entries=[entry("skill://x", frontmatter="oops"), entry("skill://y", _meta="zz"), "text", good])
    async with connect(scripted.config) as s:
        assert "hi" in await echo(s)
        uris = [e["uri"] for e in await s.all_skills()]
        assert uris == ["skill://switchboard/up/SKILL.md", "skill://up/ok/SKILL.md"]
        assert s.logged("upstream_start_failed") == []
        assert s.logged("skills_indexed")[0]["skills"] == ["ok"]


async def test_hanging_skills_list_delays_only_the_first_start(
    scripted: Scripted, connect: Any, catalog: Catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upstream_module, "SKILLS_LIST_TIMEOUT", 0.3)
    listings = []
    original = upstream_module._list_skills

    async def counted(session: Any) -> Any:
        listings.append(1)
        return await original(session)

    monkeypatch.setattr(upstream_module, "_list_skills", counted)
    scripted.set(list="hang")
    async with connect(scripted.config) as s:
        assert "hi" in await echo(s)
        await s.client.call_tool("call_tool", {"server": "up", "tool": "grow", "arguments": {}})
        assert "hi" in await echo(s)
        await s.manager.refresh_skills("up")
        await s.manager.stop("up")
        assert "hi" in await echo(s)
        assert listings == [1]  # asked once, then left alone
        cached = catalog.get("up")
        assert cached is not None and cached.skills is None and cached.tools
        assert s.logged("upstream_start_failed") == []


async def test_server_that_dies_from_skills_list_stays_usable(scripted: Scripted, connect: Any) -> None:
    scripted.set(list="crash")
    async with connect(scripted.config) as s:
        assert "hi" in await echo(s)
        assert len(s.logged("upstream_start")) == 2  # restarted once, without asking for skills


async def test_serve_skills_false_never_asks_upstreams(tmp_path: Path, table: Any, connect: Any, catalog: Catalog) -> None:
    script = tmp_path / "script.json"
    script.write_text('{"list": "crash"}', encoding="utf-8")
    server = table("up", fake={"skills": True, "skill_script": script})
    async with connect(write_config(tmp_path, {"up": server}, {"serve_skills": False})) as s:
        await echo(s)
        assert len(s.logged("upstream_start")) == 1


async def test_skills_no_longer_offered_are_forgotten(
    scripted: Scripted, connect: Any, catalog: Catalog, tmp_path: Path
) -> None:
    await index_upstream(scripted.config, catalog, tmp_path, "up")
    assert len(catalog.get("up").skills or []) == 3  # type: ignore[union-attr]
    scripted.set(declare=False)  # e.g. an update of the package, started with the same command
    async with connect(scripted.config) as s:
        await echo(s)
        assert [e["uri"] for e in await s.all_skills()] == ["skill://switchboard/up/SKILL.md"]


async def test_changes_of_a_running_upstream_are_picked_up(
    scripted: Scripted, connect: Any, catalog: Catalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra, demo = "skill://up/fake/demo/references/extra.md", "skill://up/fake/demo/SKILL.md"

    def listed(skills: list[dict[str, Any]]) -> str:
        found = next(e for e in skills if e["uri"] == demo)
        return next(r["digest"] for r in found["resources"] if r["uri"] == extra)

    async with connect(scripted.config) as s:
        await echo(s)
        old = listed(await s.all_skills())
        # a changed file: the read that no longer matches refreshes the listing
        scripted.set(files={"skill://fake/demo/references/extra.md": "changed\n"})
        content = (await s.client.read_resource(extra)).contents[0].text  # type: ignore[union-attr]
        new = listed(await s.all_skills())
        assert content == "changed\n" and new == sha(b"changed\n") != old
        # skills/get asks the upstream, and the listing follows
        scripted.set(files={"skill://fake/demo/references/extra.md": "again\n"})
        got = (await s.raw("skills/get", {"uri": demo}))["skill"]
        assert listed([got]) == listed(await s.all_skills()) == sha(b"again\n")
        # a removed skill: -32602, and gone from the listing
        scripted.set(files={"repo://fake/tools/gen/SKILL.md": None})
        gen = "skill://up/_repo/fake/tools/gen/SKILL.md"
        assert gen in [e["uri"] for e in await s.all_skills()]
        with pytest.raises(MCPError) as err:
            await s.raw("skills/get", {"uri": gen})
        assert err.value.error.code == types.INVALID_PARAMS
        assert gen not in [e["uri"] for e in await s.all_skills()]
        # added skills: a listing older than the TTL is refreshed in the background of the next one
        scripted.set()
        s.manager._upstreams["up"].conn.skills_listed_at = -1e9  # type: ignore[union-attr]
        await s.all_skills()
        with anyio.fail_after(20):
            while gen not in [e["uri"] for e in await s.all_skills()]:
                await anyio.sleep(0.05)
        # transient trouble keeps the cached entry
        monkeypatch.setattr(upstream_module, "SKILLS_LIST_TIMEOUT", 0.3)
        scripted.set(get="hang")
        assert (await s.raw("skills/get", {"uri": gen}))["skill"]["uri"] == gen


async def test_upstream_cannot_claim_foreign_uris(
    scripted: Scripted, connect: Any, catalog: Catalog, tmp_path: Path
) -> None:
    await index_upstream(scripted.config, catalog, tmp_path, "up")
    scripted.set(content_uri="skill://switchboard/victim/SKILL.md")
    async with connect(scripted.config) as s:
        read = await s.client.read_resource("skill://up/fake/demo/SKILL.md")
        assert read.contents[0].uri == "skill://up/switchboard/victim/SKILL.md"
        scripted.set(content_uri="no-scheme")
        read = await s.client.read_resource("skill://up/fake/live/SKILL.md")
        assert read.contents[0].uri == "skill://up/fake/live/SKILL.md"
    scripted.set(content_uri="skill://../switchboard/evil/SKILL.md")
    async with connect(scripted.config) as s:  # a new client: the first one caches the read
        read = await s.client.read_resource("skill://up/fake/demo/SKILL.md")
        assert read.contents[0].uri == "skill://up/fake/demo/SKILL.md"
