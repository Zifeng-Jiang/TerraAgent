"""TerraAgent — an AI runtime for Earth-observation workflows."""

import tomllib
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path


def _read_pyproject_version() -> str | None:
    """Read the source-tree version when package metadata is unavailable."""
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if not pyproject.exists():
        return None
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    return data.get("project", {}).get("version")


def _resolve_version() -> str:
    try:
        return _pkg_version("terraagent-ai")
    except PackageNotFoundError:
        # Source checkouts often import terraagent without installed dist-info.
        return _read_pyproject_version() or "0.2.0"


__version__ = _resolve_version()
__logo__ = "🌍"

from terraagent.facade import RunResult, TerraAgent  # noqa: E402

__all__ = ["TerraAgent", "RunResult"]
