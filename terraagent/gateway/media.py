"""TerraAgent inbound session media routing (VISION / TEXT_INLINE / FILE_PATH)."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from terraagent.agent.context import normalize_session_media_rel
from terraagent.gateway.upload_types import ConsumptionMode, classify_upload
from terraagent.runtime.context import TerraAgentRunContext
from terraagent.sandbox.client import TerraAgentSandboxClient
from terraagent.utils.document import extract_text

_DEFAULT_MAX_FILE_SIZE = 50 * 1024 * 1024

_FILE_PATH_LABELS: dict[str, str] = {
    ".tif": "GeoTIFF raster",
    ".tiff": "GeoTIFF raster",
    ".shp": "vector/shapefile",
    ".gpkg": "GeoPackage vector",
    ".geojson": "GeoJSON vector",
    ".kml": "KML vector",
    ".kmz": "KMZ vector",
    ".zip": "archive",
    ".nc": "NetCDF",
    ".hdf": "HDF",
    ".h5": "HDF5",
    ".jp2": "JPEG2000 raster",
    ".vrt": "VRT raster",
    ".las": "LAS point cloud",
    ".laz": "LAZ point cloud",
}


@dataclass
class AttachmentManifestEntry:
    rel: str
    mode: ConsumptionMode
    size_bytes: int | None = None
    unreadable: bool = False
    skipped: bool = False
    label: str = ""


@dataclass
class ProcessedSessionMedia:
    text: str
    media_refs: list[str] = field(default_factory=list)
    vision_refs: list[str] = field(default_factory=list)


def _extension(rel: str) -> str:
    return Path(rel.replace("\\", "/")).suffix.lower()


def _file_path_label(rel: str) -> str:
    ext = _extension(rel)
    return _FILE_PATH_LABELS.get(ext, f"file ({ext or 'unknown'})")


def _manifest_line(entry: AttachmentManifestEntry) -> str:
    if entry.unreadable:
        return f"- {entry.rel} — unreadable via sandbox-runner; path kept for retry"
    if entry.skipped:
        size_mb = (entry.size_bytes or 0) / (1024 * 1024)
        return f"- {entry.rel} — skipped (too large: {size_mb:.1f} MB)"
    if entry.mode == ConsumptionMode.VISION:
        return f"- {entry.rel} — vision photo; included as image above"
    if entry.mode == ConsumptionMode.TEXT_INLINE:
        return f"- {entry.rel} — document; text extracted inline above"
    label = entry.label or _file_path_label(entry.rel)
    if entry.mode == ConsumptionMode.FILE_PATH:
        if _extension(entry.rel) in {".tif", ".tiff"}:
            return (
                f"- {entry.rel} — {label}; use exec_python (rasterio/GDAL); "
                "not sent as vision image"
            )
        if _extension(entry.rel) == ".shp":
            return (
                f"- {entry.rel} — {label}; use exec_python (geopandas/fiona), "
                "path under session root"
            )
        return f"- {entry.rel} — {label}; use exec_python or read_file under session root"
    return f"- {entry.rel}"


def format_attachment_manifest(entries: list[AttachmentManifestEntry]) -> str:
    if not entries:
        return ""
    lines = [_manifest_line(entry) for entry in entries]
    return "[Attached files]\n" + "\n".join(lines)


def _extract_text_from_bytes(rel: str, raw: bytes) -> str | None:
    """Run document extraction on in-memory bytes via a temp file (not session path)."""
    suffix = _extension(rel) or ".bin"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
        tmp.write(raw)
        tmp.flush()
        extracted = extract_text(Path(tmp.name))
    if not extracted or extracted.startswith("[error:"):
        return None
    return extracted


def _file_size_from_stat(stat: dict[str, object]) -> int | None:
    size = stat.get("size")
    return int(size) if isinstance(size, int | float) and size >= 0 else None


def process_session_media(
    text: str,
    media_refs: list[str],
    ctx: TerraAgentRunContext,
    runner: TerraAgentSandboxClient | None = None,
    *,
    max_file_size: int = _DEFAULT_MAX_FILE_SIZE,
) -> ProcessedSessionMedia:
    """Route session attachments by consumption mode without Agent-local session I/O."""
    client = runner or TerraAgentSandboxClient(ctx.config)
    kept_refs: list[str] = []
    vision_refs: list[str] = []
    manifest_entries: list[AttachmentManifestEntry] = []
    doc_texts: list[str] = []

    for ref in media_refs:
        if not isinstance(ref, str) or not ref.strip():
            continue
        rel = normalize_session_media_rel(ctx, ref)
        if rel is None:
            logger.warning("Skipping unrecognized session media reference: {}", ref)
            continue

        kept_refs.append(rel)
        mode = classify_upload(rel)
        sandbox_path = f"{ctx.layout.sandbox_session_root}/{rel}"

        if mode == ConsumptionMode.FILE_PATH:
            try:
                stat = client.internal_stat_file(sandbox_path, ctx)
            except Exception as exc:
                logger.warning("Failed to stat session media {} via runner: {}", rel, exc)
                stat = {"exists": False, "is_file": False, "size": None}
            if not stat.get("exists") or not stat.get("is_file"):
                manifest_entries.append(
                    AttachmentManifestEntry(rel=rel, mode=mode, unreadable=True),
                )
                continue
            manifest_entries.append(
                AttachmentManifestEntry(
                    rel=rel,
                    mode=ConsumptionMode.FILE_PATH,
                    size_bytes=_file_size_from_stat(stat),
                    label=_file_path_label(rel),
                ),
            )
            continue

        raw: bytes | None = None
        try:
            raw = client.internal_read_bytes(sandbox_path, ctx)
        except Exception as exc:
            logger.warning("Failed to read session media {} via runner: {}", rel, exc)

        if raw is None:
            manifest_entries.append(
                AttachmentManifestEntry(rel=rel, mode=mode, unreadable=True),
            )
            continue

        size = len(raw)
        if size > max_file_size:
            manifest_entries.append(
                AttachmentManifestEntry(
                    rel=rel,
                    mode=mode,
                    size_bytes=size,
                    skipped=True,
                    label=_file_path_label(rel),
                ),
            )
            continue

        header = raw[:16]
        mode = classify_upload(rel, header)

        if mode == ConsumptionMode.VISION:
            vision_refs.append(rel)
            manifest_entries.append(
                AttachmentManifestEntry(rel=rel, mode=mode, size_bytes=size),
            )
            continue

        if mode == ConsumptionMode.TEXT_INLINE:
            extracted = _extract_text_from_bytes(rel, raw)
            if extracted:
                name = Path(rel).name
                doc_texts.append(f"[File: {name}]\n{extracted}")
            manifest_entries.append(
                AttachmentManifestEntry(rel=rel, mode=mode, size_bytes=size),
            )
            continue

        manifest_entries.append(
            AttachmentManifestEntry(
                rel=rel,
                mode=ConsumptionMode.FILE_PATH,
                size_bytes=size,
                label=_file_path_label(rel),
            ),
        )

    augmented = text
    if doc_texts:
        augmented = augmented + "\n\n" + "\n\n".join(doc_texts)
    manifest = format_attachment_manifest(manifest_entries)
    if manifest:
        augmented = augmented + "\n\n" + manifest if augmented.strip() else manifest

    return ProcessedSessionMedia(
        text=augmented,
        media_refs=kept_refs,
        vision_refs=vision_refs,
    )
