"""HTTP multipart upload service for TerraAgent session files."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aiohttp import web
from loguru import logger

from terraagent.gateway.upload_types import FILE_PATH_EXTENSIONS
from terraagent.runtime.context import TerraAgentRunContext
from terraagent.runtime.user_workspace import TerraAgentPathError
from terraagent.sandbox.client import TerraAgentSandboxClient, TerraAgentSandboxError
from terraagent.utils.helpers import safe_filename

_SENDER_ID_HEADERS = (
    "X-TerraAgent-Sender-Id",
    "x-terraagent-sender-id",
)
_CONFIG_KEY = web.AppKey("runtime_config", Any)
_RUNNER_KEY = web.AppKey("terraagent_runner", TerraAgentSandboxClient | None)


class UploadError(ValueError):
    """User-visible upload validation failure."""

    def __init__(self, message: str, *, status: int = 400, reason: str = "upload_error"):
        super().__init__(message)
        self.status = status
        self.reason = reason


def _clean_identity(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if len(raw) > 128:
        raw = raw[:128]
    try:
        from terraagent.runtime.user_workspace import safe_component

        return safe_component(raw, label="sender_id")
    except TerraAgentPathError:
        return None


def _sender_id_from_request(request: web.Request) -> str | None:
    for key in _SENDER_ID_HEADERS:
        sender_id = _clean_identity(request.headers.get(key))
        if sender_id:
            return sender_id
    return _clean_identity(request.query.get("sender_id"))


def _allowed_extensions(config: Any) -> frozenset[str]:
    configured = getattr(config, "allowed_extensions", None)
    if configured:
        values = configured
    else:
        values = FILE_PATH_EXTENSIONS
    out: set[str] = set()
    for ext in values:
        normalized = str(ext or "").strip().lower()
        if not normalized:
            continue
        if not normalized.startswith("."):
            normalized = f".{normalized}"
        out.add(normalized)
    return frozenset(out or FILE_PATH_EXTENSIONS)


def _safe_upload_name(filename: str | None, allowed: frozenset[str]) -> str:
    safe = safe_filename(filename or "upload.bin") or "upload.bin"
    suffix = Path(safe).suffix.lower()
    if not suffix:
        raise UploadError("uploaded file must have an extension", reason="extension")
    if suffix not in allowed:
        raise UploadError(f"file extension is not allowed: {suffix}", reason="extension")
    return safe


async def _part_chunks(part: Any):
    while True:
        chunk = await part.read_chunk()
        if not chunk:
            break
        yield chunk


async def _write_part_stream(
    *,
    runner: TerraAgentSandboxClient,
    part: Any,
    sandbox_path: str,
    ctx: TerraAgentRunContext,
    max_file_bytes: int,
) -> None:
    try:
        await runner.stream_write_media(
            sandbox_path,
            _part_chunks(part),
            ctx,
            max_bytes=max_file_bytes,
        )
    except (UploadError, TerraAgentSandboxError, ValueError) as exc:
        try:
            runner.internal_delete_file(sandbox_path, ctx)
        except Exception:
            logger.debug("failed to clean partial upload {}", sandbox_path)
        message = str(exc).lower()
        if "too large" in message:
            raise UploadError("uploaded file is too large", status=413, reason="size") from exc
        if "empty" in message:
            raise UploadError("uploaded file is empty", reason="empty") from exc
        logger.warning("TerraAgent upload write failed for {}: {}", sandbox_path, exc)
        raise UploadError("failed to write uploaded file", status=500, reason="write") from exc


async def handle_session_files(request: web.Request) -> web.Response:
    """Accept multipart files and store them in the current TerraAgent session data/ dir."""
    config = request.app[_CONFIG_KEY]
    upload_config = getattr(config, "upload", config)
    sender_id = _sender_id_from_request(request)
    if sender_id is None:
        raise UploadError("missing sender identity", status=400, reason="identity")
    chat_id = request.match_info.get("chat_id", "")
    try:
        ctx = TerraAgentRunContext.from_config(
            config,
            sender_id=sender_id,
            chat_id=chat_id,
            session_key=f"websocket:{chat_id}",
        )
    except TerraAgentPathError as exc:
        raise UploadError(str(exc), status=400, reason="identity") from exc

    allowed = _allowed_extensions(upload_config)
    max_file_bytes = int(getattr(upload_config, "max_file_bytes", 512 * 1024 * 1024))
    runner = request.app[_RUNNER_KEY] or TerraAgentSandboxClient(config)
    reader = await request.multipart()
    files: list[dict[str, str]] = []

    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name not in {"file", "files"}:
            await part.release()
            continue
        name = _safe_upload_name(part.filename, allowed)
        rel = f"data/{name}"
        sandbox_path = f"{ctx.layout.sandbox_session_root}/{rel}"
        await _write_part_stream(
            runner=runner,
            part=part,
            sandbox_path=sandbox_path,
            ctx=ctx,
            max_file_bytes=max_file_bytes,
        )
        files.append({"ref": rel, "name": name})

    if not files:
        raise UploadError("multipart request did not contain files", reason="missing_files")
    return web.json_response({"files": files})


@web.middleware
async def upload_error_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        return await handler(request)
    except UploadError as exc:
        return web.json_response(
            {"error": str(exc), "reason": exc.reason},
            status=exc.status,
        )
    except Exception:
        logger.exception("TerraAgent upload request failed")
        return web.json_response(
            {"error": "upload failed", "reason": "internal"},
            status=500,
        )


def create_app(config: Any, *, runner: TerraAgentSandboxClient | None = None) -> web.Application:
    app = web.Application(client_max_size=0, middlewares=[upload_error_middleware])
    app[_CONFIG_KEY] = config
    app[_RUNNER_KEY] = runner
    app.router.add_post("/api/sessions/{chat_id}/files", handle_session_files)
    return app
