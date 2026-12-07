"""Session upload consumption modes for TerraAgent attachments."""

from __future__ import annotations

from enum import Enum
from pathlib import Path

from terraagent.utils.document import SUPPORTED_EXTENSIONS

VISION_EXTENSIONS: frozenset[str] = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
})

FILE_PATH_EXTENSIONS: frozenset[str] = frozenset({
    ".tif",
    ".tiff",
    ".shp",
    ".gpkg",
    ".geojson",
    ".kml",
    ".kmz",
    ".zip",
    ".nc",
    ".hdf",
    ".h5",
    ".jp2",
    ".vrt",
    ".las",
    ".laz",
})

# Text/tabular extensions from document.py minus vision image types.
TEXT_INLINE_EXTENSIONS: frozenset[str] = frozenset(
    ext
    for ext in SUPPORTED_EXTENSIONS
    if ext not in VISION_EXTENSIONS and ext not in FILE_PATH_EXTENSIONS
)


class ConsumptionMode(str, Enum):
    VISION = "vision"
    TEXT_INLINE = "text_inline"
    FILE_PATH = "file_path"


def _extension_for(ref: str) -> str:
    return Path(str(ref or "").replace("\\", "/")).suffix.lower()


def classify_upload(rel: str, header: bytes | None = None) -> ConsumptionMode:
    """Classify a session-relative upload by extension (and optional magic bytes)."""
    _ = header
    ext = _extension_for(rel)
    if ext in {".tif", ".tiff"}:
        return ConsumptionMode.FILE_PATH
    if ext in VISION_EXTENSIONS:
        return ConsumptionMode.VISION
    if ext in FILE_PATH_EXTENSIONS:
        return ConsumptionMode.FILE_PATH
    if ext in TEXT_INLINE_EXTENSIONS:
        return ConsumptionMode.TEXT_INLINE
    return ConsumptionMode.FILE_PATH


def is_vision_ref(ref: str) -> bool:
    """Return True when *ref* should be hydrated as a vision image block."""
    return classify_upload(ref) == ConsumptionMode.VISION


def filter_vision_refs(refs: list[str]) -> list[str]:
    """Keep only VISION session media references, preserving order."""
    out: list[str] = []
    for ref in refs:
        if isinstance(ref, str) and ref.strip() and is_vision_ref(ref):
            out.append(ref)
    return out
