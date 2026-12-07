"""Sandbox-runner owned storage primitives for per-user profile files."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Literal

from filelock import FileLock

from terraagent.runtime.paths import terraagent_templates_dir

ProfileTarget = Literal["soul", "user"]

_PROFILE_FILENAMES: dict[ProfileTarget, str] = {
    "soul": "SOUL.md",
    "user": "USER.md",
}


class TerraAgentProfileStorageError(ValueError):
    """Raised when a typed profile operation violates its contract."""


def validate_profile_target(target: str) -> ProfileTarget:
    normalized = str(target or "").strip().lower()
    if normalized not in _PROFILE_FILENAMES:
        raise TerraAgentProfileStorageError("profile target must be 'soul' or 'user'")
    return normalized  # type: ignore[return-value]


def ensure_user_profile(
    user_root: Path,
    *,
    max_chars: int,
    templates_dir: Path | None = None,
) -> dict[str, bool]:
    """Create missing profile files from packaged templates without overwriting."""
    root = _validated_user_root(user_root)
    templates = templates_dir or terraagent_templates_dir()
    created: dict[str, bool] = {}
    root.mkdir(parents=True, exist_ok=True)
    with _profile_lock(root):
        for target, filename in _PROFILE_FILENAMES.items():
            destination = root / filename
            if destination.exists():
                if not destination.is_file():
                    raise TerraAgentProfileStorageError(f"{filename} is not a regular file")
                _read_profile_file(destination, max_chars=max_chars)
                created[target] = False
                continue
            template = templates / filename
            if not template.is_file():
                raise TerraAgentProfileStorageError(f"missing profile template: {filename}")
            content = _read_profile_file(template, max_chars=max_chars)
            _atomic_write_text(destination, content)
            created[target] = True
    return created


def read_user_profile(user_root: Path, target: str, *, max_chars: int) -> str:
    """Read one typed profile file under a user-level lock."""
    root = _validated_user_root(user_root)
    typed_target = validate_profile_target(target)
    ensure_user_profile(root, max_chars=max_chars)
    with _profile_lock(root):
        return _read_profile_file(root / _PROFILE_FILENAMES[typed_target], max_chars=max_chars)


def edit_user_profile(
    user_root: Path,
    target: str,
    *,
    old_text: str,
    new_text: str,
    max_chars: int,
) -> dict[str, int | str]:
    """Replace one exact, unique fragment and atomically persist the result."""
    root = _validated_user_root(user_root)
    typed_target = validate_profile_target(target)
    if not isinstance(old_text, str) or not old_text:
        raise TerraAgentProfileStorageError("old_text must be a non-empty exact fragment")
    if not isinstance(new_text, str):
        raise TerraAgentProfileStorageError("new_text must be text")
    _validate_text(old_text, label="old_text", max_chars=max_chars)
    _validate_text(new_text, label="new_text", max_chars=max_chars)
    ensure_user_profile(root, max_chars=max_chars)
    filename = _PROFILE_FILENAMES[typed_target]
    with _profile_lock(root):
        path = root / filename
        current = _read_profile_file(path, max_chars=max_chars)
        matches = current.count(old_text)
        if matches != 1:
            raise TerraAgentProfileStorageError(
                f"old_text must match exactly once; found {matches} matches"
            )
        updated = current.replace(old_text, new_text, 1)
        _validate_text(updated, label=filename, max_chars=max_chars)
        _atomic_write_text(path, updated)
    return {"target": typed_target, "characters": len(updated)}


def _validated_user_root(user_root: Path) -> Path:
    root = Path(user_root)
    if not root.name.startswith("uid_") or root.name in {"uid_", "uid_.."}:
        raise TerraAgentProfileStorageError("invalid TerraAgent user profile root")
    return root


def _profile_lock(user_root: Path) -> FileLock:
    return FileLock(str(user_root / ".profile.lock"), timeout=30)


def _validate_text(content: str, *, label: str, max_chars: int) -> None:
    if "\x00" in content:
        raise TerraAgentProfileStorageError(f"{label} contains a NUL byte")
    try:
        content.encode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise TerraAgentProfileStorageError(f"{label} is not valid UTF-8 text") from exc
    if len(content) > max_chars:
        raise TerraAgentProfileStorageError(
            f"{label} exceeds the {max_chars}-character profile limit"
        )


def _read_profile_file(path: Path, *, max_chars: int) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="strict")
    except UnicodeError as exc:
        raise TerraAgentProfileStorageError(f"{path.name} is not valid UTF-8") from exc
    _validate_text(content, label=path.name, max_chars=max_chars)
    return content


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
        text=True,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="strict") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
