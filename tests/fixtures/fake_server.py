"""A small stdio MCP server used by the test-suite as an upstream.

Usage::

    python tests/fixtures/fake_server.py [--name NAME]
        [--tools echo,add,slow,crash,bump_tools,fail,sloppy,progress,grow,big,image,ask]
        [--startup-delay SECS] [--fail-start] [--marker-file PATH] [--page-size N]
        [--grandchild-file PATH] [--instructions TEXT] [--resources] [--fail-while PATH]
        [--skills] [--skill-page-size N] [--skill-script PATH]

On start it appends one line to ``--marker-file`` (so tests can prove whether it was spawned)
and writes a line to stderr. ``--grandchild-file`` spawns a child process that appends its pid as a line to
that file every 50 ms, so tests can verify that stopping the server kills its whole tree.
``--instructions`` is returned in the InitializeResult. Opt-in tools: ``progress(steps)`` reports
progress against the request's progressToken; ``grow()`` adds a tool named ``grown`` and, like
Colab, announces tools/list_changed only right before answering the *next* request.
``big(lines)`` returns that many numbered text lines (plus structuredContent); ``image()`` returns
a tiny PNG; ``ask(question)`` sends ``elicitation/create`` to the client (if it advertised the
capability) and reports the answer. ``--resources`` adds the resources and prompts capabilities
(``mem://readme``, ``mem://big``, ``mem://pixel``, template ``mem://item/{id}``, prompt ``greet``).
``--fail-while PATH`` fails the start like ``--fail-start`` while PATH exists.
``--skills`` declares the io.modelcontextprotocol/skills extension (and resources) and serves
``skills/list`` (paged by ``--skill-page-size``), ``skills/get`` and the skill files: ``demo``
(``skill://fake/demo/...``, two files), ``gen`` (``repo://fake/tools/gen/SKILL.md``, a non-skill
scheme) and ``live`` (``resources: "dynamic"``). ``--skill-script PATH`` names a JSON file, read on
every request, that changes this: ``declare`` (false: no extension), ``files`` ({uri: text}, merged
over the default files; null removes one), ``entries`` (replaces the skills/list entries),
``list`` / ``get`` ("hang": never answer, "crash": exit) and ``content_uri`` (the URI claimed by reads).

Deliberately standard-library only: importing the MCP SDK costs seconds per spawn (tens of
seconds on a loaded Windows box), which the lifecycle tests pay on every start. The protocol
is the handshake era (initialize / tools/list / tools/call / tools/list_changed) over
newline-delimited JSON-RPC; the SDK client used by the tests validates every response.
Each request is served on its own thread, so a running ``slow`` call never blocks others.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

ALL_TOOLS = ("echo", "add", "slow", "crash", "bump_tools")  # the default set; the others are opt-in
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
SERVER_ERROR = -32000  # first code of JSON-RPC's implementation-defined server error range

_HEARTBEAT = (
    "import os, sys, time\n"
    "while True:\n"
    "    open(sys.argv[1], 'a').write(f'{os.getpid()}\\n'); time.sleep(0.05)\n"
)


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}


TOOL_DEFS: dict[str, dict[str, Any]] = {
    "echo": {
        "name": "echo",
        "title": "Echo",
        "description": "Echo the given text back. Useful for testing round trips.",
        "inputSchema": _schema({"text": {"type": "string"}}, ["text"]),
        "annotations": {"readOnlyHint": True},
    },
    "add": {
        "name": "add",
        "description": "Add two numbers and return the sum.",
        "inputSchema": _schema({"a": {"type": "number"}, "b": {"type": "number"}}, ["a", "b"]),
        "outputSchema": _schema({"result": {"type": "number"}}, ["result"]),
    },
    "slow": {
        "name": "slow",
        "description": "Sleep for the given number of seconds, then reply.",
        "inputSchema": _schema({"seconds": {"type": "number"}}, ["seconds"]),
    },
    "crash": {
        "name": "crash",
        "description": "Terminate the server process immediately.",
        "inputSchema": _schema({}, []),
    },
    "bump_tools": {
        "name": "bump_tools",
        "description": "Add a new tool named 'bumped' and announce tools/list_changed.",
        "inputSchema": _schema({}, []),
    },
    "fail": {
        "name": "fail",
        "description": "Answer with a JSON-RPC error (code -32000) carrying the given message.",
        "inputSchema": _schema({"message": {"type": "string"}}, ["message"]),
    },
    "sloppy": {
        "name": "sloppy",
        "description": "Return useful text with structuredContent that violates the outputSchema.",
        "inputSchema": _schema({}, []),
        "outputSchema": _schema({"n": {"type": "integer"}}, ["n"]),
    },
    "garble": {
        "name": "garble",
        "description": "Answer with a line that is not valid JSON (a broken reply).",
        "inputSchema": _schema({}, []),
    },
    "progress": {
        "name": "progress",
        "description": "Report progress `steps` times (if the caller asked for progress), then reply.",
        "inputSchema": _schema({"steps": {"type": "integer"}}, []),
    },
    "grow": {
        "name": "grow",
        "description": "Add a tool named 'grown'; tools/list_changed is sent before the next reply.",
        "inputSchema": _schema({}, []),
    },
    "big": {
        "name": "big",
        "description": "Return `lines` numbered lines of text (a large result).",
        "inputSchema": _schema({"lines": {"type": "integer"}}, ["lines"]),
    },
    "image": {
        "name": "image",
        "description": "Return a caption and a tiny PNG image.",
        "inputSchema": _schema({}, []),
    },
    # v0.4 (usage audit) shapes, opt-in: a job queue with polling and wrapped / renamed arguments.
    "get_job": {
        "name": "get_job",
        "description": "Get the state of one job (each answer counts how often it was asked).",
        "inputSchema": _schema({"job_id": {"type": "string"}}, ["job_id"]),
        "annotations": {"readOnlyHint": True},
    },
    "wait_for_job": {
        "name": "wait_for_job",
        "description": "Block until the job changes state, then return it.",
        "inputSchema": _schema({"job_id": {"type": "string"}}, ["job_id"]),
        "annotations": {"readOnlyHint": True},
    },
    "list_queue": {
        "name": "list_queue",
        "description": "List queued and running jobs.",
        "inputSchema": _schema({}, []),
        "annotations": {"readOnlyHint": True},
    },
    "submit_job": {
        "name": "submit_job",
        "description": "Submit a job described by `spec`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spec": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "command": {"type": "string"}},
                    "required": ["name", "command"],
                },
                "priority": {"type": "string", "enum": ["low", "normal", "high"]},
            },
            "required": ["spec"],
            "additionalProperties": False,
        },
    },
    "get_history": {
        "name": "get_history",
        "description": "Job history of a model or model family.",
        "inputSchema": _schema({"model_or_family": {"type": "string"}, "days": {"type": "integer"}}, ["model_or_family"]),
        "annotations": {"readOnlyHint": True},
    },
    "ask": {
        "name": "ask",
        "description": "Ask the user a question via elicitation and report the answer.",
        "inputSchema": _schema({"question": {"type": "string"}}, ["question"]),
    },
}

PIXEL_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
RESOURCES = [
    {"uri": "mem://readme", "name": "readme", "description": "Read me first.", "mimeType": "text/plain"},
    {"uri": "mem://big", "name": "big", "description": "A large text resource.", "mimeType": "text/plain"},
    {"uri": "mem://pixel", "name": "pixel", "description": "A one-pixel PNG.", "mimeType": "image/png"},
]
TEMPLATES = [{"uriTemplate": "mem://item/{id}", "name": "item", "description": "One item by id."}]
PROMPTS = [
    {
        "name": "greet",
        "description": "Greet someone by name.",
        "arguments": [{"name": "name", "description": "Who to greet.", "required": True}],
    }
]

BUMPED_TOOL: dict[str, Any] = {
    "name": "bumped",
    "description": "A tool that appeared after bump_tools was called.",
    "inputSchema": _schema({}, []),
}

GROWN_TOOL: dict[str, Any] = {
    "name": "grown",
    "description": "A tool that appeared after grow was called.",
    "inputSchema": _schema({}, []),
}


SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
SKILL_FILES = {
    "skill://fake/demo/SKILL.md": (
        "---\nname: demo\ndescription: Use when testing pass-through skills.\nlicense: MIT\n---\n\n"
        "# Demo\n\nThe first half is ALPHA. Read references/extra.md for the rest.\n"
    ),
    "skill://fake/demo/references/extra.md": "The second half is OMEGA-9.\n",
    "repo://fake/tools/gen/SKILL.md": "---\nname: gen\ndescription: Use when generating things.\n---\n\n# Gen\n",
}
DYNAMIC_SKILL = "skill://fake/live/SKILL.md"


def _skill_entries(files: dict[str, str]) -> list[dict[str, Any]]:
    def manifest(prefix: str) -> list[dict[str, Any]]:
        return [
            {"uri": u, "digest": "sha256:" + hashlib.sha256(t.encode()).hexdigest(), "size": len(t.encode())}
            for u, t in files.items()
            if u.startswith(prefix)
        ]

    entries = [
        {
            "uri": "skill://fake/demo/SKILL.md",
            "frontmatter": {"name": "demo", "description": "Use when testing pass-through skills.", "license": "MIT"},
            "resources": manifest("skill://fake/demo/"),
            "_meta": {"example.org/kept": True},
        },
        {
            "uri": "repo://fake/tools/gen/SKILL.md",
            "frontmatter": {"name": "gen", "description": "Use when generating things."},
            "resources": manifest("repo://fake/tools/gen/"),
        },
        {
            "uri": DYNAMIC_SKILL,
            "frontmatter": {"name": "live", "description": "Use when you need the current time."},
            "resources": "dynamic",
        },
    ]
    return [e for e in entries if e["uri"] in files or e["uri"] == DYNAMIC_SKILL]


class Garbled(Exception):
    """Raised by the garble tool: reply with an unparseable line instead of a result."""


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _text(text: str, **extra: Any) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], **extra}


class FakeServer:
    """Serves MCP over this process's stdin/stdout until stdin closes."""

    def __init__(
        self,
        name: str,
        tool_names: list[str],
        page_size: int | None,
        instructions: str | None,
        resources: bool = False,
        skills: bool = False,
        skill_page_size: int | None = None,
        skill_script: Path | None = None,
    ) -> None:
        self.name = name
        self.tools = [TOOL_DEFS[t] for t in tool_names]
        self.page_size = page_size
        self.instructions = instructions
        self.resources = resources
        self.skills = skills
        self.skill_page_size = skill_page_size
        self.skill_script = skill_script
        self.announce_on_next = False  # grow(): send list_changed before the next reply
        self.client_capabilities: dict[str, Any] = {}
        self._out = sys.stdout.buffer
        self._write_lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, list[dict[str, Any]]]] = {}  # our requests to the client
        self._next_id = 0
        self.asked = 0  # get_job answers so far

    def script(self) -> dict[str, Any]:
        path = self.skill_script
        return json.loads(path.read_text(encoding="utf-8")) if path is not None and path.exists() else {}

    def skill_files(self) -> dict[str, str]:
        merged = {**SKILL_FILES, **self.script().get("files", {})}
        return {uri: text for uri, text in merged.items() if text is not None}

    def skill_entries(self, action: str) -> list[dict[str, Any]]:
        script = self.script()
        if script.get(action) == "crash":
            os._exit(3)
        if script.get(action) == "hang":
            time.sleep(3600)
        return script.get("entries") or _skill_entries(self.skill_files())

    def send(self, message: dict[str, Any]) -> None:
        data = (json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode("utf-8")
        with self._write_lock:
            self._out.write(data)
            self._out.flush()

    def serve(self) -> None:
        for raw in sys.stdin.buffer:
            if not raw.strip():
                continue
            message = json.loads(raw)
            if "method" in message and "id" in message:  # notifications are ignored
                threading.Thread(target=self.handle, args=(message,), daemon=True).start()
            elif "id" in message and (waiter := self._pending.pop(str(message["id"]), None)) is not None:
                waiter[1].append(message)  # the client's answer to one of our requests
                waiter[0].set()

    def request(self, method: str, params: dict[str, Any], timeout: float = 30) -> dict[str, Any]:
        """Send a request to the client and wait for its response message."""
        with self._write_lock:
            self._next_id += 1
            request_id = f"srv-{self._next_id}"
        done, answer = threading.Event(), []
        self._pending[request_id] = (done, answer)
        self.send({"id": request_id, "method": method, "params": params})
        if not done.wait(timeout):
            raise RpcError(SERVER_ERROR, f"no answer to {method}")
        return answer[0]

    def handle(self, message: dict[str, Any]) -> None:
        with self._write_lock:
            announce, self.announce_on_next = self.announce_on_next, False
        if announce:
            self.send({"method": "notifications/tools/list_changed"})
        try:
            result = self.dispatch(message["method"], message.get("params") or {})
        except Garbled:
            with self._write_lock:
                self._out.write(b'{"jsonrpc": "2.0", "id": ' + json.dumps(message["id"]).encode() + b', "result": {"content": [\n')
                self._out.flush()
        except RpcError as exc:
            self.send({"id": message["id"], "error": {"code": exc.code, "message": str(exc)}})
        else:
            self.send({"id": message["id"], "result": result})

    def dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        match method:
            case "initialize":
                self.client_capabilities = params.get("capabilities") or {}
                capabilities: dict[str, Any] = {"tools": {"listChanged": True}}
                if self.resources:
                    capabilities |= {"resources": {}, "prompts": {}}
                if self.skills and self.script().get("declare", True):
                    capabilities |= {"resources": {}, "extensions": {SKILLS_EXTENSION: {}}}
                result = {
                    "protocolVersion": params["protocolVersion"],
                    "capabilities": capabilities,
                    "serverInfo": {"name": self.name, "version": "1.0"},
                }
                if self.instructions:
                    result["instructions"] = self.instructions
                return result
            case "ping":
                return {}
            case "tools/list":
                start = int(params.get("cursor") or 0)
                end = len(self.tools) if self.page_size is None else start + self.page_size
                page: dict[str, Any] = {"tools": self.tools[start:end]}
                if end < len(self.tools):
                    page["nextCursor"] = str(end)
                return page
            case "tools/call":
                token = (params.get("_meta") or {}).get("progressToken")
                return self.call(params["name"], params.get("arguments") or {}, token)
            case "resources/list" if self.resources or self.skills:
                return {"resources": RESOURCES if self.resources else []}
            case "resources/templates/list" if self.resources or self.skills:
                return {"resourceTemplates": TEMPLATES if self.resources else []}
            case "resources/read" if self.skills and (
                params["uri"] in self.skill_files() or params["uri"].startswith("skill://fake/live/")
            ):
                return {"contents": [self.read_skill(params["uri"])]}
            case "resources/read" if self.resources:
                return {"contents": [self.read(params["uri"])]}
            case "skills/list" if self.skills:
                entries = self.skill_entries("list")
                start = int(params.get("cursor") or 0)
                end = len(entries) if self.skill_page_size is None else start + self.skill_page_size
                result: dict[str, Any] = {"skills": entries[start:end], "ttlMs": 1000, "cacheScope": "public"}
                if end < len(entries):
                    result["nextCursor"] = str(end)
                return result
            case "skills/get" if self.skills:
                found = [e for e in self.skill_entries("get") if e["uri"] == params.get("uri")]
                if not found:
                    raise RpcError(INVALID_PARAMS, f"unknown skill: {params.get('uri')}")
                return {"skill": found[0], "ttlMs": 1000, "cacheScope": "public"}
            case "prompts/list" if self.resources:
                return {"prompts": PROMPTS}
            case "prompts/get" if self.resources:
                if params.get("name") != "greet":
                    raise RpcError(INVALID_PARAMS, f"unknown prompt: {params.get('name')}")
                who = (params.get("arguments") or {}).get("name", "you")
                message = {"role": "user", "content": {"type": "text", "text": f"Say hello to {who}."}}
                return {"description": "Greeting", "messages": [message]}
        raise RpcError(METHOD_NOT_FOUND, f"method not found: {method}")

    def read_skill(self, uri: str) -> dict[str, Any]:
        if uri == DYNAMIC_SKILL:
            text = "---\nname: live\ndescription: Use when you need the current time.\n---\n\nSee now.md.\n"
        elif uri.startswith("skill://fake/live/"):
            text = f"generated {uri.rsplit('/', 1)[1]}\n"
        else:
            text = self.skill_files()[uri]
        return {"uri": self.script().get("content_uri", uri), "mimeType": "text/markdown", "text": text}

    def read(self, uri: str) -> dict[str, Any]:
        if uri == "mem://readme":
            return {"uri": uri, "mimeType": "text/plain", "text": "Hello from the fake server."}
        if uri == "mem://big":
            text = "".join(f"resource line {i:05d}\n" for i in range(4000))
            return {"uri": uri, "mimeType": "text/plain", "text": text}
        if uri == "mem://pixel":
            return {"uri": uri, "mimeType": "image/png", "blob": PIXEL_PNG}
        if uri.startswith("mem://item/"):
            return {"uri": uri, "mimeType": "text/plain", "text": f"item {uri.rsplit('/', 1)[1]}"}
        raise RpcError(INVALID_PARAMS, f"unknown resource: {uri}")

    def call(self, tool: str, args: dict[str, Any], progress_token: str | int | None = None) -> dict[str, Any]:
        if tool not in {t["name"] for t in self.tools}:
            raise RpcError(INVALID_PARAMS, f"unknown tool: {tool}")
        match tool:
            case "echo":
                return _text(str(args.get("text", "")))
            case "add":
                total = args["a"] + args["b"]
                return _text(str(total), structuredContent={"result": total})
            case "slow":
                time.sleep(float(args.get("seconds", 1)))
                return _text("done")
            case "crash":
                print(f"{self.name}: crashing on request", file=sys.stderr, flush=True)
                os._exit(3)
            case "bump_tools":
                if BUMPED_TOOL not in self.tools:
                    self.tools.append(BUMPED_TOOL)
                self.send({"method": "notifications/tools/list_changed"})
                return _text("bumped")
            case "fail":
                raise RpcError(SERVER_ERROR, str(args.get("message", "failed")))
            case "garble":
                raise Garbled
            case "sloppy":
                return _text("useful text", structuredContent={"n": "oops"})
            case "progress":
                steps = int(args.get("steps", 3))
                for step in range(1, steps + 1):
                    if progress_token is not None:
                        params = {"progressToken": progress_token, "progress": step, "total": steps}
                        self.send({"method": "notifications/progress", "params": {**params, "message": f"step {step}"}})
                    time.sleep(0.02)
                return _text(f"progressed {steps}")
            case "grow":
                if GROWN_TOOL not in self.tools:
                    self.tools.append(GROWN_TOOL)
                with self._write_lock:
                    self.announce_on_next = True
                return _text("grew")
            case "big":
                lines = int(args.get("lines", 1000))
                text = "".join(f"line {i:06d} of a big result\n" for i in range(lines))
                return _text(text, structuredContent={"lines": lines})
            case "image":
                return {
                    "content": [
                        {"type": "text", "text": "a pixel"},
                        {"type": "image", "data": PIXEL_PNG, "mimeType": "image/png"},
                    ]
                }
            case "get_job":
                if args.get("job_id") == "bad":
                    return _text("no such job", isError=True)
                with self._write_lock:
                    self.asked += 1
                    asked = self.asked
                return _text(f"job {args.get('job_id')} running (answer {asked})")
            case "wait_for_job":
                return _text(f"job {args.get('job_id')} finished")
            case "submit_job" | "get_history" | "list_queue":
                return _text(f"{tool} ok: {json.dumps(args, sort_keys=True)}")
            case "ask":
                if "elicitation" not in self.client_capabilities:
                    return _text("elicitation unsupported")
                schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
                params = {"mode": "form", "message": str(args.get("question", "?")), "requestedSchema": schema}
                answer = self.request("elicitation/create", params)
                if "error" in answer:
                    return _text(f"elicitation error: {answer['error'].get('message')}")
                result = answer["result"]
                return _text(f"{result.get('action')}: {json.dumps(result.get('content'))}")
            case _:
                return _text("ok")  # "bumped" and any other listed no-op tool


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="fake")
    parser.add_argument("--tools", default=",".join(ALL_TOOLS))
    parser.add_argument("--startup-delay", type=float, default=0.0)
    parser.add_argument("--fail-start", action="store_true")
    parser.add_argument("--marker-file", type=Path)
    parser.add_argument("--page-size", type=int)
    parser.add_argument("--grandchild-file", type=Path)
    parser.add_argument("--instructions")
    parser.add_argument("--resources", action="store_true")
    parser.add_argument("--fail-while", type=Path)
    parser.add_argument("--skills", action="store_true")
    parser.add_argument("--skill-page-size", type=int)
    parser.add_argument("--skill-script", type=Path)
    opts = parser.parse_args()

    if opts.marker_file:
        with opts.marker_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{opts.name} {os.getpid()} {time.time()}\n")
    print(f"{opts.name}: starting (pid {os.getpid()})", file=sys.stderr, flush=True)
    if opts.grandchild_file:
        subprocess.Popen(
            [sys.executable, "-c", _HEARTBEAT, str(opts.grandchild_file)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
    if opts.startup_delay:
        time.sleep(opts.startup_delay)
    if opts.fail_start or (opts.fail_while and opts.fail_while.exists()):
        print(f"{opts.name}: fatal: missing credentials (simulated startup failure)", file=sys.stderr, flush=True)
        sys.exit(2)

    tools = [t for t in opts.tools.split(",") if t]
    FakeServer(
        opts.name,
        tools,
        opts.page_size,
        opts.instructions,
        opts.resources,
        opts.skills,
        opts.skill_page_size,
        opts.skill_script,
    ).serve()


if __name__ == "__main__":
    main()
