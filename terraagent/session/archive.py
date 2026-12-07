"""TerraAgent session-archive store.

It exposes only the session archive needed for context consolidation.
"""

from __future__ import annotations

import json
from contextlib import suppress
from datetime import datetime
from typing import Any

from loguru import logger

from terraagent.runtime.context import require_terraagent_context
from terraagent.sandbox.client import TerraAgentSandboxClient
from terraagent.session.consolidator import format_messages_for_archive
from terraagent.utils.helpers import strip_think, truncate_text

_RAW_ARCHIVE_MAX_CHARS = 16_000
_HISTORY_ENTRY_HARD_CAP = 64_000


class TerraAgentSessionArchiveStore:
    """Session-scoped archive writer for TerraAgent TerraAgentSessionConsolidator output."""

    def __init__(
        self,
        *,
        runner_client: TerraAgentSandboxClient | None = None,
    ):
        self._runner = runner_client

    @property
    def _runner_client(self) -> TerraAgentSandboxClient:
        if self._runner is None:
            self._runner = TerraAgentSandboxClient(require_terraagent_context().config)
        return self._runner

    @property
    def history_sandbox_path(self) -> str:
        return require_terraagent_context().layout.sandbox_history_file

    @property
    def cursor_sandbox_path(self) -> str:
        return require_terraagent_context().layout.sandbox_consolidator_cursor_path

    def append_history(self, entry: str, *, max_chars: int | None = None) -> int:
        limit = max_chars if max_chars is not None else _HISTORY_ENTRY_HARD_CAP
        cursor = self._next_cursor()
        raw = entry.rstrip()
        if len(raw) > limit:
            raw = truncate_text(raw, limit)
        content = strip_think(raw)
        record = {
            "cursor": cursor,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "content": content,
        }
        ctx = require_terraagent_context()
        self._runner_client.internal_append_jsonl(self.history_sandbox_path, record, ctx)
        self._runner_client.internal_write_text_atomic(
            self.cursor_sandbox_path,
            str(cursor),
            ctx,
        )
        return cursor

    def raw_archive(self, messages: list[dict], *, max_chars: int | None = None) -> None:
        limit = max_chars if max_chars is not None else _RAW_ARCHIVE_MAX_CHARS
        formatted = truncate_text(format_messages_for_archive(messages), limit)
        self.append_history(f"[RAW] {len(messages)} messages\n{formatted}")
        logger.warning("TerraAgent consolidation degraded: raw-archived {} messages", len(messages))

    def _next_cursor(self) -> int:
        with suppress(ValueError, TypeError):
            raw = self._runner_client.internal_read_text(
                self.cursor_sandbox_path,
                require_terraagent_context(),
            )
            return int((raw or "").strip()) + 1
        return max((int(e.get("cursor", 0)) for e in self.read_entries()), default=0) + 1

    def read_entries(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        raw = self._runner_client.internal_read_text(
            self.history_sandbox_path,
            require_terraagent_context(),
        )
        if not raw:
            return entries
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            with suppress(json.JSONDecodeError):
                data = json.loads(line)
                if isinstance(data, dict):
                    entries.append(data)
        return entries
