"""TerraAgent WebUI display transcript store (history/transcript.jsonl via runner)."""

from __future__ import annotations

import json
import threading
import time
from collections import defaultdict
from typing import Any, Callable

from loguru import logger

from terraagent.runtime.context import TerraAgentRunContext
from terraagent.sandbox.client import TerraAgentSandboxClient
from terraagent.session.replay import (
    WEBUI_TRANSCRIPT_SCHEMA_VERSION,
    replay_transcript_to_ui_messages,
)

_BUFFER_FLUSH_INTERVAL_S = 0.5
_MAX_TRANSCRIPT_FILE_BYTES = 8 * 1024 * 1024


class TerraAgentTranscriptStore:
    """Append-only WebUI transcript backed by sandbox-runner internal FS."""

    _buffers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    _buffer_lock = threading.Lock()
    _last_flush: dict[str, float] = {}

    def __init__(self, runner_client: TerraAgentSandboxClient | None = None):
        self._runner = runner_client

    def _runner_client(self, ctx: TerraAgentRunContext) -> TerraAgentSandboxClient:
        return self._runner or TerraAgentSandboxClient(ctx.config)

    @staticmethod
    def _buffer_key(ctx: TerraAgentRunContext, transcript_key: str) -> str:
        return f"{ctx.sender_id}:{transcript_key}"

    def append_object(
        self,
        ctx: TerraAgentRunContext,
        transcript_key: str,
        obj: dict[str, Any],
        *,
        flush: bool = False,
    ) -> None:
        dup = json.loads(json.dumps(obj, ensure_ascii=False))
        key = self._buffer_key(ctx, transcript_key)
        with self._buffer_lock:
            self._buffers[key].append(dup)
            if flush:
                self._flush_locked(ctx, transcript_key, key)
                return
            last = self._last_flush.get(key, 0.0)
            if time.monotonic() - last >= _BUFFER_FLUSH_INTERVAL_S:
                self._flush_locked(ctx, transcript_key, key)

    def flush(self, ctx: TerraAgentRunContext, transcript_key: str) -> None:
        key = self._buffer_key(ctx, transcript_key)
        with self._buffer_lock:
            self._flush_locked(ctx, transcript_key, key)

    def _flush_locked(
        self,
        ctx: TerraAgentRunContext,
        transcript_key: str,
        buffer_key: str,
    ) -> None:
        pending = self._buffers.pop(buffer_key, [])
        if not pending:
            return
        sandbox_path = ctx.layout.sandbox_session_transcript_path
        runner = self._runner_client(ctx)
        for obj in pending:
            raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
            if len(raw.encode("utf-8")) > _MAX_TRANSCRIPT_FILE_BYTES:
                raise ValueError("webui transcript line too large")
            runner.internal_append_jsonl(
                sandbox_path,
                obj,
                ctx,
            )
        self._last_flush[buffer_key] = time.monotonic()

    def read_lines(self, ctx: TerraAgentRunContext, transcript_key: str) -> list[dict[str, Any]]:
        self.flush(ctx, transcript_key)
        text = self._runner_client(ctx).internal_read_text(
            ctx.layout.sandbox_session_transcript_path,
            ctx,
        )
        if not text:
            return []
        if len(text.encode("utf-8")) > _MAX_TRANSCRIPT_FILE_BYTES:
            logger.warning("webui transcript too large, skipping: {}", transcript_key)
            return []
        lines_out: list[dict[str, Any]] = []
        for line_no, line in enumerate(text.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("bad jsonl at {} line {}", transcript_key, line_no)
                continue
            if isinstance(obj, dict):
                lines_out.append(obj)
        return lines_out

    def delete(self, ctx: TerraAgentRunContext, transcript_key: str) -> bool:
        key = self._buffer_key(ctx, transcript_key)
        with self._buffer_lock:
            self._buffers.pop(key, None)
            self._last_flush.pop(key, None)
        return self._runner_client(ctx).internal_delete_file(
            ctx.layout.sandbox_session_transcript_path,
            ctx,
        )

    def build_response(
        self,
        ctx: TerraAgentRunContext,
        transcript_key: str,
        *,
        augment_user_media: Callable[[list[str]], list[dict[str, Any]]] | None = None,
        rewrite_assistant_text: Callable[[str], str] | None = None,
        augment_assistant_media: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any] | None:
        lines = self.read_lines(ctx, transcript_key)
        if not lines:
            return None

        msgs = replay_transcript_to_ui_messages(
            lines,
            augment_user_media=augment_user_media,
            rewrite_assistant_text=rewrite_assistant_text,
            augment_assistant_media=augment_assistant_media,
        )
        return {
            "schemaVersion": WEBUI_TRANSCRIPT_SCHEMA_VERSION,
            "sessionKey": transcript_key,
            "messages": msgs,
        }
