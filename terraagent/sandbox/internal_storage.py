"""Storage primitives owned by the TerraAgent sandbox-runner data plane.

These helpers are implementation details of sandbox-runner internal RPCs.  They
must never be called by the Agent runtime with host paths derived from model
input; callers first resolve and authorize a typed sandbox path.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any


def atomic_write_text(path: Path, content: str, *, fsync: bool = False) -> None:
    """Atomically replace a runner-owned UTF-8 file, optionally durably."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(temporary, path)
        if fsync and os.name != "nt":
            directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def snapshot_text_file(
    path: Path,
    *,
    sandbox_path: str,
    max_bytes: int,
) -> dict[str, Any]:
    """Return a bounded UTF-8 snapshot for an already-authorized runner path."""
    try:
        if not path.exists() or not path.is_file():
            return {"path": sandbox_path, "exists": False, "text": ""}
        size = path.stat().st_size
        if size > max_bytes:
            return {
                "path": sandbox_path,
                "exists": True,
                "text": None,
                "oversized": True,
            }
        raw = path.read_bytes()
    except OSError:
        return {
            "path": sandbox_path,
            "exists": path.exists(),
            "text": None,
            "unreadable": True,
        }
    if b"\x00" in raw:
        return {"path": sandbox_path, "exists": True, "text": None, "binary": True}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"path": sandbox_path, "exists": True, "text": None, "binary": True}
    return {
        "path": sandbox_path,
        "exists": True,
        "text": text.replace("\r\n", "\n"),
    }
