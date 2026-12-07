from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from terraagent.config.schema import RuntimeConfig, TerraAgentUploadConfig
from terraagent.gateway.upload_server import create_app


class RecordingRunner:
    def __init__(self) -> None:
        self.bytes: dict[str, bytes] = {}
        self.deleted: list[str] = []
        self.write_bytes_calls = 0

    def internal_write_bytes_atomic(self, sandbox_path: str, content: bytes, context: Any) -> None:
        _ = context
        self.write_bytes_calls += 1
        self.bytes[sandbox_path] = content

    def internal_delete_file(self, sandbox_path: str, context: Any) -> bool:
        _ = context
        self.deleted.append(sandbox_path)
        return self.bytes.pop(sandbox_path, None) is not None

    async def stream_write_media(
        self,
        sandbox_path: str,
        chunks: Any,
        context: Any,
        *,
        max_bytes: int,
    ) -> dict[str, Any]:
        _ = context
        payload = bytearray()
        async for chunk in chunks:
            payload.extend(chunk)
            if len(payload) > max_bytes:
                raise ValueError("uploaded file is too large")
        if not payload:
            raise ValueError("uploaded file is empty")
        self.bytes[sandbox_path] = bytes(payload)
        return {"size": len(payload)}


def _config(tmp_path: Path, *, max_file_bytes: int = 1024) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
        upload=TerraAgentUploadConfig(max_file_bytes=max_file_bytes),
    )


async def _client(config: RuntimeConfig, runner: RecordingRunner) -> TestClient:
    client = TestClient(TestServer(create_app(config, runner=runner)))
    await client.start_server()
    return client


def _form(filename: str, payload: bytes) -> FormData:
    form = FormData()
    form.add_field("files", payload, filename=filename, content_type="application/octet-stream")
    return form


@pytest.mark.asyncio
async def test_upload_writes_session_data_and_preserves_extension(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner()
    client = await _client(config, runner)
    try:
        resp = await client.post(
            "/api/sessions/chat-1/files?sender_id=abc123",
            data=_form("dem.tif", b"tiff-bytes"),
        )
        body = await resp.json()
    finally:
        await client.close()

    assert resp.status == 200
    assert body == {"files": [{"ref": "data/dem.tif", "name": "dem.tif"}]}
    assert runner.bytes == {"/workspace/sessions/chat-1/data/dem.tif": b"tiff-bytes"}
    assert runner.write_bytes_calls == 0


@pytest.mark.asyncio
async def test_upload_rejects_disallowed_extension(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner()
    client = await _client(config, runner)
    try:
        resp = await client.post(
            "/api/sessions/chat-1/files?sender_id=abc123",
            data=_form("note.txt", b"hello"),
        )
        body = await resp.json()
    finally:
        await client.close()

    assert resp.status == 400
    assert body["reason"] == "extension"
    assert runner.bytes == {}


@pytest.mark.asyncio
async def test_upload_rejects_oversize_file(tmp_path: Path) -> None:
    config = _config(tmp_path, max_file_bytes=4)
    runner = RecordingRunner()
    client = await _client(config, runner)
    try:
        resp = await client.post(
            "/api/sessions/chat-1/files?sender_id=abc123",
            data=_form("dem.tif", b"12345"),
        )
        body = await resp.json()
    finally:
        await client.close()

    assert resp.status == 413
    assert body["reason"] == "size"
    assert runner.bytes == {}


@pytest.mark.asyncio
async def test_upload_rejects_missing_sender_id(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner()
    client = await _client(config, runner)
    try:
        resp = await client.post(
            "/api/sessions/chat-1/files",
            data=_form("dem.tif", b"tiff-bytes"),
        )
        body = await resp.json()
    finally:
        await client.close()

    assert resp.status == 400
    assert body["reason"] == "identity"
