"""Tests for the tool catalog cache and offline search."""

from __future__ import annotations

import dataclasses
import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_switchboard.catalog import (
    CATALOG_VERSION,
    Catalog,
    SearchHit,
    ToolEntry,
    search_confidence,
)
from mcp_switchboard.config import ServerSpec


def _schema(*params: str) -> dict:
    return {"type": "object", "properties": {p: {"type": "string"} for p in params}}


SPECS = {
    "github": ServerSpec(
        name="github",
        description="GitHub: repos, issues, pull requests, code search",
        tags=("git", "pr", "issues"),
        command="npx",
        args=("-y", "@modelcontextprotocol/server-github"),
    ),
    "postgres": ServerSpec(
        name="postgres",
        description="PostgreSQL database access (read-only)",
        tags=("sql", "db"),
        command="npx",
        args=("-y", "@modelcontextprotocol/server-postgres"),
    ),
    "browser": ServerSpec(
        name="browser",
        description="Headless browser automation with Playwright",
        tags=("web", "playwright"),
        command="npx",
        args=("@playwright/mcp",),
    ),
    "filesystem": ServerSpec(
        name="filesystem",
        description="Read and write local files and directories",
        tags=("files",),
        command="npx",
        args=("-y", "@modelcontextprotocol/server-filesystem", "C:/work"),
    ),
    "slack": ServerSpec(
        name="slack",
        description="Slack workspace: channels, messages, users",
        tags=("chat",),
        url="https://slack.example/mcp",
        transport="http",
    ),
}

TOOLS: dict[str, list[tuple[str, str, tuple[str, ...]]]] = {
    "github": [
        ("create_pull_request", "Create a new pull request in a GitHub repository.",
         ("owner", "repo", "title", "body", "head", "base", "draft")),
        ("list_pull_requests", "List and filter repository pull requests.",
         ("owner", "repo", "state", "sort", "direction")),
        ("get_pull_request", "Get details of a specific pull request.", ("owner", "repo", "pull_number")),
        ("merge_pull_request", "Merge a pull request.", ("owner", "repo", "pull_number", "merge_method")),
        ("create_issue", "Create a new issue in a GitHub repository.", ("owner", "repo", "title", "body")),
        ("list_issues", "List issues in a GitHub repository with filtering options.",
         ("owner", "repo", "state", "labels")),
        ("search_code", "Search for code across GitHub repositories.", ("q", "page", "per_page")),
        ("delete_branch", "Delete a branch.", ("owner", "repo", "branch")),
    ],
    "postgres": [
        ("query", "Run a read-only SQL query against the database.", ("sql",)),
        ("list_tables", "List all tables in a schema.", ("schema",)),
        ("describe_table", "Show columns, types and constraints of a table.", ("schema", "table")),
        ("list_schemas", "List database schemas.", ()),
        ("explain_query", "Show the execution plan for a SQL statement.", ("sql", "analyze")),
        ("get_table_stats", "Row counts and size statistics for tables.", ("schema",)),
    ],
    "browser": [
        ("navigate", "Navigate to a URL.", ("url",)),
        ("take_screenshot", "Take a screenshot of the current page or a specific element.",
         ("filename", "element", "fullPage")),
        ("snapshot", "Capture accessibility snapshot of the current page, better than screenshot.", ()),
        ("click", "Perform click on a web page element.", ("element", "ref")),
        ("type_text", "Type text into an editable element.", ("element", "ref", "text", "submit")),
        ("pdf_save", "Save the current page as PDF.", ("filename",)),
    ],
    "filesystem": [
        ("read_file", "Read the complete contents of a file from the file system.", ("path",)),
        ("write_file", "Create a new file or completely overwrite an existing file with new content.",
         ("path", "content")),
        ("list_directory", "Get a detailed listing of all files and directories in a specified path.",
         ("path",)),
        ("search_files", "Recursively search for files and directories matching a pattern.",
         ("path", "pattern")),
        ("move_file", "Move or rename files and directories.", ("source", "destination")),
        ("get_file_info", "Retrieve detailed metadata about a file or directory.", ("path",)),
    ],
}


def _entries(server: str) -> list[ToolEntry]:
    return [
        ToolEntry(server=server, name=name, description=desc, input_schema=_schema(*params))
        for name, desc, params in TOOLS[server]
    ]


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    cat = Catalog(tmp_path / "cache" / "catalog.json")
    for server in TOOLS:
        cat.update(server, SPECS[server].fingerprint(), _entries(server))
    return cat


def _top(cat: Catalog, query: str, servers: list[ServerSpec] | None = None) -> tuple[str, str | None]:
    hits = cat.search(query, servers if servers is not None else list(SPECS.values()))
    assert hits, f"no hits for {query!r}"
    return hits[0].server, hits[0].tool


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("open pull request", ("github", "create_pull_request")),
        ("sql query", ("postgres", "query")),
        ("screenshot webpage", ("browser", "take_screenshot")),
        ("read file", ("filesystem", "read_file")),
        ("list issues", ("github", "list_issues")),
        ("merge a PR", ("github", "merge_pull_request")),
        ("go to url", ("browser", "navigate")),
        ("query plan", ("postgres", "explain_query")),
        ("createPullRequest", ("github", "create_pull_request")),
        ("list_tables", ("postgres", "list_tables")),
        ("rename file", ("filesystem", "move_file")),
        ("post message to slack channel", ("slack", None)),
    ],
)
def test_search_finds_the_right_tool(catalog: Catalog, query: str, expected: tuple) -> None:
    assert _top(catalog, query) == expected


def test_search_only_given_servers(catalog: Catalog) -> None:
    hits = catalog.search("pull request", [SPECS["postgres"], SPECS["browser"]])
    assert all(h.server in {"postgres", "browser"} for h in hits)


def test_search_respects_allow_deny(catalog: Catalog) -> None:
    gh = dataclasses.replace(SPECS["github"], deny_tools=("delete_*", "create_*"))
    tools = {h.tool for h in catalog.search("create delete pull request branch", [gh], limit=50)}
    assert "get_pull_request" in tools
    assert not {"create_pull_request", "create_issue", "delete_branch"} & tools


def test_unindexed_or_stale_server_gives_server_level_hit(catalog: Catalog) -> None:
    stale = dataclasses.replace(SPECS["github"], args=("-y", "other-package"))
    hits = catalog.search("pull request", [stale])
    assert [(h.server, h.tool) for h in hits] == [("github", None)]
    assert hits[0].summary.startswith("GitHub")
    assert catalog.search("kubernetes", [SPECS["slack"]]) == []


def test_search_deterministic_and_limited(catalog: Catalog) -> None:
    servers = list(SPECS.values())
    first = catalog.search("list", servers, limit=4)
    assert len(first) == 4
    assert first == catalog.search("list", list(reversed(servers)), limit=4)
    keys = [(-h.score, h.server, h.tool or "") for h in catalog.search("list", servers, limit=50)]
    assert keys == sorted(keys)


def test_search_empty_or_stopword_query(catalog: Catalog) -> None:
    assert catalog.search("", list(SPECS.values())) == []
    assert catalog.search("the of to", list(SPECS.values())) == []
    assert catalog.search("query", list(SPECS.values()), limit=0) == []


def test_never_indexed_errored_server_gives_server_level_hit(tmp_path: Path) -> None:
    cat = Catalog(tmp_path / "catalog.json")
    spec = SPECS["postgres"]
    cat.record_error("postgres", spec.fingerprint(), "boom")
    assert not cat.is_fresh(spec)
    assert _top(cat, "sql query", [spec]) == ("postgres", None)


def test_failed_start_keeps_indexed_tools_for_every_process(catalog: Catalog) -> None:
    """A start failure in one gateway must not hide the shared cached tools from the others."""
    spec = SPECS["github"]
    other = Catalog(catalog.path)
    other.record_error("github", spec.fingerprint(), "GITHUB_TOKEN is not set")
    catalog.load()
    assert catalog.is_fresh(spec)
    assert _top(catalog, "create issue", [spec]) == ("github", "create_issue")
    assert catalog.get("github").error == "GITHUB_TOKEN is not set"


def test_synonyms_do_not_outrank_the_exact_word(catalog: Catalog) -> None:
    """Several synonyms of one query word ("get", "retrieve" for "read") must not add up."""
    descriptions = {
        "read_file": "Read the complete contents of a file from the file system. Handles various text "
        "encodings and provides detailed error messages if the file cannot be read. Use this tool when "
        "you need to examine the contents of a single file.",
        "get_file_info": "Retrieve detailed metadata about a file or directory. Returns comprehensive "
        "information including size, creation time, last modified time, permissions, and type. This tool "
        "is perfect for understanding file characteristics without reading the actual content.",
        "edit_file": "Make line-based edits to a text file. Each edit replaces exact line sequences.",
        "list_directory": "Get a detailed listing of all files and directories in a specified path.",
        "move_file": "Move or rename files and directories.",
    }
    entries = [ToolEntry("filesystem", name, desc, _schema("path")) for name, desc in descriptions.items()]
    catalog.update("filesystem", SPECS["filesystem"].fingerprint(), entries)
    assert _top(catalog, "read a file") == ("filesystem", "read_file")


def test_roundtrip_and_atomic_save(tmp_path: Path, catalog: Catalog) -> None:
    entry = ToolEntry(
        server="x", name="t", description="d", input_schema={"type": "object"},
        output_schema={"type": "object"}, annotations={"readOnlyHint": True}, title="T",
    )
    catalog.update("x", "fp", [entry])
    reloaded = Catalog(catalog.path)
    assert reloaded.find_tool("x", "t") == entry
    assert reloaded.get("github") is not None and len(reloaded.get("github").tools) == 8
    assert reloaded.find_tool("x", "nope") is None and reloaded.find_tool("nope", "t") is None
    leftovers = [p.name for p in catalog.path.parent.iterdir() if p.name not in ("catalog.json", "catalog.json.lock")]
    assert leftovers == []


def test_freshness_and_error_lifecycle(tmp_path: Path) -> None:
    cat = Catalog(tmp_path / "catalog.json")
    spec = SPECS["github"]
    assert not cat.is_fresh(spec)
    cat.update("github", spec.fingerprint(), _entries("github"))
    assert cat.is_fresh(spec)
    cat.record_error("github", spec.fingerprint(), "spawn failed")
    got = cat.get("github")
    assert got is not None and got.error == "spawn failed" and len(got.tools) == 8
    assert cat.is_fresh(spec)  # the failure is recorded, the indexed tools stay usable
    cat.update("github", spec.fingerprint(), _entries("github"))
    assert cat.is_fresh(spec) and cat.get("github").error is None
    changed = dataclasses.replace(spec, args=("-y", "other"))
    cat.record_error("github", changed.fingerprint(), "spawn failed")
    assert not cat.is_fresh(changed) and cat.get("github").tools == []
    cat.drop("github")
    assert cat.get("github") is None
    assert Catalog(cat.path).get("github") is None


def test_concurrent_processes_do_not_lose_entries(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    script = (
        "import sys\n"
        "from pathlib import Path\nfrom mcp_switchboard.catalog import Catalog\n"
        "for i in range(40):\n"
        "    Catalog(Path(sys.argv[1])).update(f'{sys.argv[2]}{i}', 'fp', [])\n"
    )
    procs = [subprocess.Popen([sys.executable, "-c", script, str(path), prefix]) for prefix in "ab"]
    assert [p.wait(timeout=60) for p in procs] == [0, 0]
    assert len(json.loads(path.read_text(encoding="utf-8"))["servers"]) == 80


def test_unpersisted_change_is_kept_in_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cat = Catalog(tmp_path / "catalog.json")

    def fail() -> None:
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(cat, "save", fail)
    with pytest.raises(PermissionError):
        cat.update("github", "fp", _entries("github"))
    assert cat.get("github") is not None and len(cat.get("github").tools) == 8


def test_instances_do_not_clobber_each_other(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    a, b = Catalog(path), Catalog(path)
    a.update("github", "f1", _entries("github"))
    b.update("postgres", "f2", _entries("postgres"))
    merged = Catalog(path)
    assert merged.get("github") is not None and merged.get("postgres") is not None


@pytest.mark.parametrize(
    "content", ["{not json", "[]", '{"version": 99, "servers": {}}', '{"version": 2, "servers": {"x": 1}}']
)
def test_corrupt_file_loads_empty(tmp_path: Path, content: str) -> None:
    path = tmp_path / "catalog.json"
    path.write_text(content, encoding="utf-8")
    cat = Catalog(path)
    assert cat.get("x") is None
    cat.update("y", "fp", [])
    assert json.loads(path.read_text(encoding="utf-8"))["servers"]["y"]["tools"] == []


def test_default_path_uses_state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_SWITCHBOARD_HOME", str(tmp_path))
    assert Catalog().path == tmp_path / "cache" / "catalog.json"


def test_summary() -> None:
    def entry(desc: str, title: str | None = None) -> ToolEntry:
        return ToolEntry(server="s", name="n", description=desc, input_schema={}, title=title)

    assert entry("Create a PR. Then more text.").summary() == "Create a PR."
    assert entry("First line\nsecond line").summary() == "First line"
    assert entry("  \n  Leading   blank\n").summary() == "Leading blank"
    long = entry("word " * 100).summary(max_len=20)
    assert len(long) <= 20 and long.endswith("…")
    assert entry("", title="Fancy Title").summary() == "Fancy Title"
    assert entry("e.g. this stays together").summary() == "e.g. this stays together"


def test_summary_of_a_hard_wrapped_docstring_continues_the_first_sentence() -> None:
    """MCP for Blender wraps its docstrings at ~90 columns: a summary must not stop mid-sentence."""
    render_cloud = """
    The final render: the open scene rendered with Cycles on cloud GPUs, paid from the user's
    RenderBoy credit, with the frames downloaded into Blender. Only when the user asks for it: ask
    them first.
    """
    entry = ToolEntry(server="blender", name="render_cloud", description=render_cloud, input_schema={})
    assert entry.summary() == (
        "The final render: the open scene rendered with Cycles on cloud GPUs, paid from the user's "
        "RenderBoy credit, with the frames downloaded into Blender."
    )
    long_line = "Run a SQL query against the analytics database and return the"
    for rest in ("\nArgs:\n  sql: the query", "\n- one\n- two", "\n\nMore text."):  # sections, lists, paragraphs
        assert ToolEntry("s", "q", long_line + rest, {}).summary() == long_line


def test_base_tools_are_the_tools_listed_at_the_last_start(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    cat = Catalog(path)

    def tool(name: str) -> ToolEntry:
        return ToolEntry(server="colab", name=name, description="", input_schema={})

    cat.update("colab", "fp", [tool("connect")], at_start=True)
    cat.update("colab", "fp", [tool("connect"), tool("run_cell")])  # a re-list after the connect call
    loaded = Catalog(path).get("colab")
    assert loaded is not None and loaded.base_tools == ["connect"] and loaded.runtime_tools() == ["run_cell"]
    cat.record_error("colab", "fp", "boom")
    assert Catalog(path).get("colab").base_tools == ["connect"]
    cat.update("colab", "other-fp", [tool("connect")])  # another launch config: base set unknown
    assert Catalog(path).get("colab").base_tools is None and Catalog(path).get("colab").runtime_tools() == []


def test_instructions_and_server_info_are_stored(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    cat = Catalog(path)
    cat.update("blender", "fp", [], instructions="x" * 7000, server_info={"name": "Blender", "version": "1.2"})
    cat.record_error("blender", "fp", "boom")  # a failed start keeps them
    loaded = Catalog(path).get("blender")
    assert loaded is not None and loaded.error == "boom"
    assert loaded.instructions is not None and len(loaded.instructions) == 6000 and loaded.instructions.endswith("…")
    assert loaded.server_info == {"name": "Blender", "version": "1.2"}
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == CATALOG_VERSION
    cat.update("blender", "fp", [])
    assert Catalog(path).get("blender").instructions is None  # refreshed on every listing


def test_version_2_catalogs_are_still_read(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    tool = {"server": "gh", "name": "t", "description": "d", "input_schema": {}}
    entry = {"fingerprint": "fp", "indexed_at": 1.0, "error": None, "tools": [tool]}
    path.write_text(json.dumps({"version": 2, "servers": {"gh": entry}}), encoding="utf-8")
    loaded = Catalog(path).get("gh")
    assert loaded is not None and loaded.tools[0].name == "t" and loaded.instructions is None


def test_hits_explain_why_and_parts_sum_to_score(catalog: Catalog) -> None:
    hit = catalog.search("screenshot page", list(SPECS.values()))[0]
    assert hit.tool == "take_screenshot"
    assert "name:screenshot" in hit.why and "desc:page" in hit.why
    assert set(hit.score_parts) >= {"match:screenshot", "match:page"}
    assert sum(hit.score_parts.values()) == pytest.approx(hit.score, abs=1e-3)
    exact = catalog.search("list_tables", list(SPECS.values()))[0]
    assert "exact-name" in exact.why and "exact_name" in exact.score_parts
    assert sum(exact.score_parts.values()) == pytest.approx(exact.score, abs=1e-3)
    server_hit = catalog.search("slack channel", list(SPECS.values()))[0]
    assert server_hit.tool is None and "server:slack" in server_hit.why


def test_search_confidence() -> None:
    def hit(score: float, tool: str | None = "t") -> SearchHit:
        return SearchHit("s", tool, score, "")

    assert search_confidence([]) == "no_match"
    assert search_confidence([hit(1.0)]) == "confident"
    assert search_confidence([hit(3.0), hit(2.0)]) == "confident"
    assert search_confidence([hit(2.9), hit(2.0)]) == "ambiguous"
    assert search_confidence([hit(9.0, None)]) == "ambiguous"


def test_usage_boost_reorders_matching_tools_only(catalog: Catalog) -> None:
    specs = list(SPECS.values())
    plain = catalog.search("list", specs, limit=20)
    second = plain[1]
    usage = {(second.server, second.tool): 500, ("postgres", "query"): 10_000}
    boosted = catalog.search("list", specs, limit=20, usage=usage)
    assert (boosted[0].server, boosted[0].tool) == (second.server, second.tool)
    assert "usage:500" in boosted[0].why
    factor = min(0.5 * math.log1p(500), 1.0)  # relative, capped: at most doubles the match score
    assert boosted[0].score_parts["usage"] == pytest.approx(boosted[0].match_score * factor, abs=1e-3)
    assert boosted[0].score == pytest.approx(boosted[0].match_score * (1 + factor), abs=1e-3)
    assert ("postgres", "query") not in {(h.server, h.tool) for h in boosted}  # never added
    assert catalog.search("list", specs, limit=20, usage=usage, usage_boost=0) == plain


def test_aliases_expand_query_words(catalog: Catalog) -> None:
    specs = list(SPECS.values())
    assert not catalog.search("k8s pr", [SPECS["postgres"]])
    hits = catalog.search("shot", [SPECS["browser"]], aliases={"shot": "screenshot"})
    assert hits[0].tool == "take_screenshot" and "alias:shot=screenshot" in hits[0].why
    # an alias that is a stop word / single letter still expands
    hits = catalog.search("do", specs, aliases={"do": "database query"})
    assert hits[0].server == "postgres"
    # case-insensitive keys; multi-word expansions are one alternative of the word
    hits = catalog.search("NB tables", specs, aliases={"nb": "schema"})
    assert hits[0].server == "postgres"


def test_resources_and_prompts_are_stored(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    cat = Catalog(path)
    resources = [{"uri": "file:///a", "name": "a", "mimeType": "text/plain", "description": None, "extra": 1}]
    templates = [{"uriTemplate": "file:///{p}", "name": "file"}]
    prompts = [{"name": "review", "description": "Review code", "arguments": [{"name": "code", "required": True}]}]
    cat.update("fs", "fp", [], resources=resources, resource_templates=templates, prompts=prompts)
    loaded = Catalog(path).get("fs")
    assert loaded is not None
    assert loaded.resources == [{"uri": "file:///a", "name": "a", "mimeType": "text/plain"}]
    assert loaded.resource_templates == templates and loaded.prompts == prompts
    cat.update("fs", "fp", [])  # a tools-only re-list keeps them
    cat.record_error("fs", "fp", "boom")
    assert Catalog(path).get("fs").prompts == prompts
    cat.update("fs", "fp", [], resources=[], prompts=[])
    assert Catalog(path).get("fs").resources == [] and Catalog(path).get("fs").resource_templates == templates
    cat.update("fs", "fp2", [])  # another launch config: unknown
    assert Catalog(path).get("fs").resources is None and Catalog(path).get("fs").prompts is None


def test_version_3_catalogs_are_still_read(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    tool = {"server": "gh", "name": "t", "description": "d", "input_schema": {}}
    entry = {"fingerprint": "fp", "indexed_at": 1.0, "error": None, "instructions": "hi", "tools": [tool]}
    path.write_text(json.dumps({"version": 3, "servers": {"gh": entry}}), encoding="utf-8")
    loaded = Catalog(path).get("gh")
    assert loaded is not None and loaded.instructions == "hi" and loaded.resources is None


def test_usage_boost_needs_a_tool_level_match_and_leaves_confidence_alone(tmp_path: Path) -> None:
    """S1: server-only matches get no usage boost; confidence is computed without it."""
    cat = Catalog(tmp_path / "catalog.json")
    gh = ServerSpec(name="github", command="x", description="GitHub repos")
    cat.update(
        "github",
        gh.fingerprint(),
        [
            ToolEntry("github", "create_issue", "Create a new issue", {"properties": {"title": {}}}),
            ToolEntry("github", "list_issues", "List issues", {"properties": {"repo": {}}}),
            ToolEntry("github", "search_code", "Search code", {"properties": {"q": {}}}),
        ],
    )
    hits = cat.search("repo", [gh], usage={("github", "search_code"): 40})
    code = next(h for h in hits if h.tool == "search_code")  # matched via the server description only
    assert "usage" not in code.score_parts and code.score == code.match_score
    assert hits[0].tool == "list_issues"
    flipped = cat.search("issue", [gh], usage={("github", "create_issue"): 30})
    assert flipped[0].tool == "create_issue" and "usage:30" in flipped[0].why
    assert search_confidence(flipped) == "ambiguous"  # usage alone never makes a match look certain
    assert search_confidence(cat.search("issue", [gh])) == "ambiguous"


def test_phrase_aliases_match_normalized_query_words(catalog: Catalog) -> None:
    """S5: alias keys with '-', '_', spaces or camelCase match the same words in the query."""
    specs = [SPECS["browser"]]
    for key, query in (
        ("page-shot", "page-shot please"),
        ("page_shot", "take a page shot"),
        ("pageShot", "PAGE SHOT"),
        ("Page Shot", "pageShot"),
    ):
        hits = catalog.search(query, specs, aliases={key: "screenshot"})
        assert hits and hits[0].tool == "take_screenshot", (key, query)
        assert "alias:page shot=screenshot" in hits[0].why
    # the longest key wins over a single-word one at the same position
    hits = catalog.search("page shot", specs, aliases={"page": "navigate", "page shot": "screenshot"})
    assert hits[0].tool == "take_screenshot"
