"""Which code is running: the package version plus a short hash of its source files.

The version alone does not tell an editable install's states apart; ``build_id()`` changes
with every edit of a ``.py`` file of the package, so event logs (``gateway_start.build``),
``mcp-switchboard --version`` and ``doctor`` show exactly which code ran.
"""

from __future__ import annotations

import functools
import hashlib
from pathlib import Path

from . import __version__

BUILD_CHARS = 12


@functools.cache
def build_id() -> str:
    """sha256 over the package's ``*.py`` files (relative name + bytes, sorted), first 12 hex chars."""
    root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    try:
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
            digest.update(path.read_bytes() + b"\0")
    except OSError:
        return "unknown"
    return digest.hexdigest()[:BUILD_CHARS]


def version_string() -> str:
    """``0.4.0 (build 1a2b3c4d5e6f)``."""
    return f"{__version__} (build {build_id()})"
