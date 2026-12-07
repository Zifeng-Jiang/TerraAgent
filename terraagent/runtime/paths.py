"""TerraAgent read-only instance paths (bootstrap templates, not user data)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def terraagent_templates_dir() -> Path:
    """Return the bundled bootstrap templates directory inside the terraagent package."""
    from importlib.resources import files as pkg_files

    return Path(str(pkg_files("terraagent") / "templates"))
