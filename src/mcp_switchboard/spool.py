"""Spool for oversized call results, fetched page by page with ``get_result``.

A result whose content exceeds ``settings.result_budget_bytes`` is cut into pages once, when it
is spooled, and written to ``state_home()/spool/<call_id>.json``; the agent gets a short notice
with a preview instead. Pages: text content is split into pieces of at most ``PAGE_BYTES`` (on
line boundaries where possible, consecutive text blocks share a page); every image / audio /
embedded resource / link block is a page of its own, unless it is larger than the budget, in
which case its page is a short text describing it (type, mimeType, size, uri) - an embedded
*text* resource that large is paged as text instead. ``structuredContent`` follows as JSON text
on pages of its own (skipped when a text block already carries exactly that JSON).

File format (version 2): line 1 is a JSON header (call id, server, tool, created, is_error,
size, ``offsets`` of the page lines relative to the end of the header line); every further line
is one page as a JSON list of content blocks (ASCII-escaped, so lone surrogates survive).
Reading a page reads the header and seeks to that page only. Files expire after
``spool_ttl_hours``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import mcp_types as types

from .config import state_home

logger = logging.getLogger(__name__)

PAGE_BYTES = 8192
PREVIEW_BYTES = 2048
SPOOL_VERSION = 2
_CALL_ID = re.compile(r"^[0-9a-f]{32}$")
_UTF8 = "utf-8"
_SURROGATES = "surrogatepass"  # upstream JSON may carry lone surrogates (\ud800); never fail on them


class PageRangeError(ValueError):
    """A page number outside 1..pages."""


def spool_dir() -> Path:
    """``state_home()/spool``."""
    return state_home() / "spool"


def _dumps(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _byte_len(text: str) -> int:
    return len(text.encode(_UTF8, _SURROGATES))


def result_size(result: types.CallToolResult) -> int:
    """UTF-8 size of the result's content plus structuredContent as compact JSON."""
    dumped = result.model_dump(by_alias=True, mode="json", exclude_none=True, include={"content", "structured_content"})
    return _byte_len(_dumps(dumped))


def min_size(result: types.CallToolResult) -> int:
    """A cheap lower bound of ``result_size`` (characters of text and binary data only)."""
    total = 0
    for block in result.content:
        if isinstance(block, types.TextContent):
            total += len(block.text)
        elif isinstance(block, types.ImageContent | types.AudioContent):
            total += len(block.data)
    return total


def _split_text(text: str, limit: int = PAGE_BYTES) -> list[str]:
    """``text`` cut into pieces of at most ``limit`` UTF-8 bytes, preferably after a newline.

    Encodes once and walks byte offsets (linear in the size of ``text``): a piece ends after
    the last newline in its window, else at the window end moved back to a character start.
    """
    data = text.encode(_UTF8, _SURROGATES)
    size = len(data)
    if size <= limit:
        return [text]
    pieces: list[str] = []
    pos = 0
    while size - pos > limit:
        end = pos + limit
        newline = data.rfind(b"\n", pos, end)
        if newline >= pos:
            cut = newline + 1
        else:
            cut = end
            while cut > pos and data[cut] & 0xC0 == 0x80:  # a UTF-8 continuation byte: back to a lead byte
                cut -= 1
            if cut == pos:  # limit smaller than one character
                cut = end
        pieces.append(data[pos:cut].decode(_UTF8, _SURROGATES))
        pos = cut
    pieces.append(data[pos:].decode(_UTF8, _SURROGATES))
    return pieces


def _describe(block: types.ContentBlock, size: int, budget: int) -> str:
    """A text standing in for a block too large to page."""
    parts = [f"[switchboard] {block.type} block of {size} bytes omitted (larger than the {budget}-byte budget)"]
    mime = getattr(block, "mime_type", None)
    uri = getattr(block, "uri", None)
    if isinstance(block, types.EmbeddedResource):
        mime = block.resource.mime_type
        uri = block.resource.uri
    if mime:
        parts.append(f"mimeType: {mime}")
    if uri:
        parts.append(f"uri: {uri}")
    return "\n".join(parts)


def _structured_is_duplicate(result: types.CallToolResult) -> bool:
    """Whether a text block already carries the structuredContent (as JSON)."""
    for block in result.content:
        if isinstance(block, types.TextContent) and block.text.lstrip()[:1] in ("{", "["):
            try:
                if json.loads(block.text) == result.structured_content:
                    return True
            except ValueError:
                continue
    return False


def paginate(result: types.CallToolResult, budget: int = 0) -> list[list[types.ContentBlock]]:
    """The result's content as pages (see the module docstring); never empty.

    ``budget`` > 0: a non-text block whose JSON is larger is replaced by a description.
    """
    pages: list[list[types.ContentBlock]] = []
    texts: list[str] = []

    def flush() -> None:
        if texts:
            pages.extend([types.TextContent(text=piece)] for piece in _split_text("\n".join(texts)))
            texts.clear()

    for block in result.content:
        if isinstance(block, types.TextContent):
            texts.append(block.text)
            continue
        size = _byte_len(_dumps(block.model_dump(by_alias=True, mode="json", exclude_none=True))) if budget > 0 else 0
        if budget > 0 and size > budget:
            resource = block.resource if isinstance(block, types.EmbeddedResource) else None
            if isinstance(resource, types.TextResourceContents):
                texts.append(f"[switchboard] resource {resource.uri}:\n{resource.text}")
                continue
            texts.append(_describe(block, size, budget))
            continue
        flush()
        pages.append([block])
    flush()
    if result.structured_content is not None and not _structured_is_duplicate(result):
        texts.append(json.dumps(result.structured_content, ensure_ascii=False, indent=1))
        flush()
    return pages or [[]]


def preview(result: types.CallToolResult, limit: int = PREVIEW_BYTES) -> str:
    """The first ``limit`` bytes of the result's text (or of its structuredContent as JSON)."""
    collected: list[str] = []
    length = 0
    for block in result.content:
        if isinstance(block, types.TextContent):
            piece = block.text[: limit + 1]  # characters >= bytes: enough to fill the preview
            collected.append(piece)
            length += len(piece) + 1
            if length > limit:
                break
    text = "\n".join(collected)
    if not text and result.structured_content is not None:
        text = json.dumps(result.structured_content, ensure_ascii=False)
    encoded = text.encode(_UTF8, _SURROGATES)
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode(_UTF8, errors="ignore") + "…"


def spool_notice(call_id: str, size: int, pages: int, result: types.CallToolResult) -> str:
    """The text an agent gets instead of a spooled result."""
    text = (
        f"[switchboard] Result too large ({size} bytes, {pages} pages): "
        f'call get_result(call_id="{call_id}", page=1..{pages}).'
    )
    if shown := preview(result):
        text += f"\nPreview:\n{shown}"
    return text


def with_page_footer(blocks: list[types.ContentBlock], page: int, pages: int) -> list[types.ContentBlock]:
    """``blocks`` plus a ``[switchboard] page p/P`` line when there is more than one page."""
    blocks = list(blocks)
    if pages > 1:
        blocks.append(types.TextContent(text=f"[switchboard] page {page}/{pages}"))
    return blocks


def page_of(result: types.CallToolResult, page: int, budget: int = 0) -> tuple[list[types.ContentBlock], int]:
    """(content blocks of ``page``, page count); ``page`` must be within 1..count."""
    pages = paginate(result, budget)
    if not 1 <= page <= len(pages):
        raise PageRangeError(f"page must be between 1 and {len(pages)}")
    return with_page_footer(pages[page - 1], page, len(pages)), len(pages)


@dataclass
class SpooledPage:
    call_id: str
    server: str | None
    tool: str | None
    created: float
    is_error: bool
    page: int
    pages: int
    blocks: list[types.ContentBlock]  # without the page footer


_BLOCKS = types.CallToolResult  # validates a list of content blocks via its ``content`` field


class Spool:
    """Spool files of one state directory; ``ttl_hours`` <= 0 keeps them forever."""

    def __init__(self, directory: Path | None = None, *, ttl_hours: float = 24) -> None:
        self.directory = directory if directory is not None else spool_dir()
        self.ttl_s = ttl_hours * 3600

    def path(self, call_id: str) -> Path:
        if not _CALL_ID.match(call_id):
            raise ValueError(f"not a call id: {call_id!r}")
        return self.directory / f"{call_id}.json"

    def write(
        self, call_id: str, server: str | None, tool: str | None, result: types.CallToolResult, *, budget: int = 0
    ) -> int:
        """Paginate ``result`` and store its pages atomically (temp file + ``os.replace``); returns the page count."""
        lines = [
            json.dumps(
                [b.model_dump(by_alias=True, mode="json", exclude_none=True) for b in page],
                ensure_ascii=True,
                separators=(",", ":"),
            ).encode("ascii")
            + b"\n"
            for page in paginate(result, budget)
        ]
        offsets: list[int] = []
        position = 0
        for line in lines:
            offsets.append(position)
            position += len(line)
        header = {
            "version": SPOOL_VERSION,
            "call_id": call_id,
            "server": server,
            "tool": tool,
            "created": time.time(),
            "is_error": bool(result.is_error),
            "offsets": offsets,
        }
        path = self.path(call_id)
        self.directory.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=".spool.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(json.dumps(header, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n")
                fh.writelines(lines)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return len(lines)

    def read_page(self, call_id: str, page: int) -> SpooledPage | None:
        """One page of a spooled result; None when unknown, expired or unreadable.

        Raises ``PageRangeError`` for a page outside 1..pages.
        """
        try:
            path = self.path(call_id)
            with path.open("rb") as fh:
                header: dict[str, Any] = json.loads(fh.readline())
                if header.get("version") != SPOOL_VERSION:
                    return None
                created = float(header["created"])
                offsets = [int(o) for o in header["offsets"]]
                if self._expired(created):
                    fh.close()
                    path.unlink(missing_ok=True)
                    return None
                if not 1 <= page <= len(offsets):
                    raise PageRangeError(f"page must be between 1 and {len(offsets)}")
                fh.seek(fh.tell() + offsets[page - 1])
                raw = json.loads(fh.readline())
            blocks = list(_BLOCKS.model_validate({"content": raw}).content)
        except PageRangeError:
            raise
        except (OSError, ValueError, TypeError, KeyError):
            return None
        return SpooledPage(
            call_id,
            header.get("server"),
            header.get("tool"),
            created,
            bool(header.get("is_error")),
            page,
            len(offsets),
            blocks,
        )

    def purge(self) -> int:
        """Delete expired (and stray temporary) files; returns how many were removed."""
        if self.ttl_s <= 0 or not self.directory.is_dir():
            return 0
        removed = 0
        for path in self.directory.iterdir():
            try:
                if path.is_file() and self._expired(path.stat().st_mtime):
                    path.unlink()
                    removed += 1
            except OSError:
                logger.debug("could not remove spool file %s", path, exc_info=True)
        return removed

    def _expired(self, created: float) -> bool:
        return self.ttl_s > 0 and time.time() - created > self.ttl_s
