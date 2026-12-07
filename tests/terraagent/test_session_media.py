"""Tests for TerraAgent session media routing (VISION / TEXT_INLINE / FILE_PATH)."""

from __future__ import annotations

from pathlib import Path

import pytest

from terraagent.agent.context import load_session_image_blocks
from terraagent.config.schema import RuntimeConfig
from terraagent.gateway.media import process_session_media
from terraagent.gateway.upload_types import ConsumptionMode, classify_upload, filter_vision_refs
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.sandbox.client import TerraAgentSandboxClient

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
TIFF_MAGIC = b"II*\x00" + b"\x00" * 12


def _config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
        bundled_skills=["summarize"],
    )


def _ctx(config: RuntimeConfig, chat_id: str = "chat-1") -> TerraAgentRunContext:
    return TerraAgentRunContext.from_config(
        config,
        sender_id="abc123",
        chat_id=chat_id,
        session_key=f"websocket:{chat_id}",
    )


def _patch_runner_bytes(
    monkeypatch: pytest.MonkeyPatch,
    payloads: dict[str, bytes | None] | None = None,
) -> None:
    default = {
        ".png": PNG_BYTES,
        ".jpg": b"\xff\xd8\xff" + b"\x00" * 16,
        ".tif": TIFF_MAGIC,
        ".tiff": TIFF_MAGIC,
        ".shp": b"\x00" * 32,
        ".csv": b"col1,col2\n1,2\n",
        ".pdf": None,
    }
    table = {**default, **(payloads or {})}

    def fake_read_bytes(self, sandbox_path: str, context) -> bytes | None:
        _ = self, context
        for ext, body in table.items():
            if sandbox_path.endswith(ext):
                return body
        return b"\x00" * 8

    def fake_stat_file(self, sandbox_path: str, context) -> dict[str, object]:
        _ = self, context
        for ext, body in table.items():
            if sandbox_path.endswith(ext):
                return {
                    "exists": body is not None,
                    "is_file": body is not None,
                    "size": len(body) if body is not None else None,
                }
        return {"exists": True, "is_file": True, "size": 8}

    monkeypatch.setattr(TerraAgentSandboxClient, "internal_read_bytes", fake_read_bytes)
    monkeypatch.setattr(TerraAgentSandboxClient, "internal_stat_file", fake_stat_file)


def test_classify_upload_splits_modes() -> None:
    assert classify_upload("data/a.png") == ConsumptionMode.VISION
    assert classify_upload("data/a.tif") == ConsumptionMode.FILE_PATH
    assert classify_upload("data/a.tiff") == ConsumptionMode.FILE_PATH
    assert classify_upload("data/a.shp") == ConsumptionMode.FILE_PATH
    assert classify_upload("data/a.csv") == ConsumptionMode.TEXT_INLINE


def test_filter_vision_refs() -> None:
    refs = ["data/a.png", "data/b.shp", "data/c.jpg"]
    assert filter_vision_refs(refs) == ["data/a.png", "data/c.jpg"]


def test_process_session_media_png_vision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    _patch_runner_bytes(monkeypatch)

    processed = process_session_media("describe", ["data/test.png"], ctx)
    assert processed.media_refs == ["data/test.png"]
    assert processed.vision_refs == ["data/test.png"]
    assert "[Attached files]" in processed.text


def test_process_session_media_tif_file_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    _patch_runner_bytes(monkeypatch)

    processed = process_session_media("analyze", ["data/dem.tif"], ctx)
    assert processed.media_refs == ["data/dem.tif"]
    assert processed.vision_refs == []
    assert "GeoTIFF" in processed.text
    assert "exec_python" in processed.text


def test_process_session_media_file_path_does_not_read_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)

    def fail_read_bytes(self, sandbox_path: str, context) -> bytes | None:
        _ = self, sandbox_path, context
        raise AssertionError("FILE_PATH attachments must not be read into memory")

    def fake_stat_file(self, sandbox_path: str, context) -> dict[str, object]:
        _ = self, sandbox_path, context
        return {"exists": True, "is_file": True, "size": 200 * 1024 * 1024}

    monkeypatch.setattr(TerraAgentSandboxClient, "internal_read_bytes", fail_read_bytes)
    monkeypatch.setattr(TerraAgentSandboxClient, "internal_stat_file", fake_stat_file)

    processed = process_session_media("analyze", ["data/big.tif"], ctx)

    assert processed.media_refs == ["data/big.tif"]
    assert "GeoTIFF" in processed.text
    assert "too large" not in processed.text


def test_process_session_media_shp_file_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    _patch_runner_bytes(monkeypatch)

    processed = process_session_media("count", ["data/license.shp"], ctx)
    assert processed.media_refs == ["data/license.shp"]
    assert processed.vision_refs == []
    assert "shapefile" in processed.text
    assert "geopandas" in processed.text


def test_process_session_media_csv_text_inline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    _patch_runner_bytes(monkeypatch)

    processed = process_session_media("summarize", ["data/table.csv"], ctx)
    assert processed.media_refs == ["data/table.csv"]
    assert processed.vision_refs == []
    assert "col1,col2" in processed.text


def test_process_session_media_read_failure_keeps_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)

    def fake_read_bytes(self, sandbox_path: str, context) -> bytes | None:
        _ = self, context, sandbox_path
        return None

    monkeypatch.setattr(TerraAgentSandboxClient, "internal_read_bytes", fake_read_bytes)

    processed = process_session_media("hello", ["data/missing.png"], ctx)
    assert processed.media_refs == ["data/missing.png"]
    assert processed.vision_refs == []
    assert "unreadable" in processed.text


def test_process_session_media_mixed_attachments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    _patch_runner_bytes(monkeypatch)

    processed = process_session_media(
        "go",
        ["data/a.jpg", "data/b.shp", "data/c.csv"],
        ctx,
    )
    assert processed.media_refs == ["data/a.jpg", "data/b.shp", "data/c.csv"]
    assert processed.vision_refs == ["data/a.jpg"]
    assert "shapefile" in processed.text
    assert "col1,col2" in processed.text


def test_process_session_media_does_not_use_local_session_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    _patch_runner_bytes(monkeypatch)

    original_is_file = Path.is_file

    def guarded_is_file(self: Path) -> bool:
        normalized = str(self).replace("\\", "/")
        if "/data/" in normalized or normalized.startswith("data/"):
            raise AssertionError(f"local is_file must not be used for session media: {self}")
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", guarded_is_file)

    processed = process_session_media("x", ["data/x.png", "data/y.shp"], ctx)
    assert processed.vision_refs == ["data/x.png"]
    assert "data/y.shp" in processed.media_refs


def test_load_session_image_blocks_skips_tif(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    _patch_runner_bytes(monkeypatch)
    try:
        blocks = load_session_image_blocks(ctx, ["data/dem.tif"])
    finally:
        reset_terraagent_context(token)

    assert blocks == []
