"""Sandbox-runner-backed TerraAgent session management."""

from __future__ import annotations

import json
import posixpath
from contextlib import suppress
from datetime import datetime
from typing import Any

from loguru import logger

from terraagent.runtime.user_workspace import (
    TerraAgentPathError,
    external_id_path_component,
    safe_component,
    session_key_for_chat,
)
from terraagent.session.base import (
    FILE_MAX_MESSAGES,
    Session,
    _message_preview_text,
    _sanitize_assistant_replay_text,
)

__all__ = [
    "FILE_MAX_MESSAGES",
    "Session",
    "TerraAgentSession",
    "TerraAgentSessionManager",
]
from terraagent.agent.context import (
    assemble_user_content_with_media,
    load_session_image_blocks,
)
from terraagent.gateway.upload_types import filter_vision_refs, is_vision_ref
from terraagent.runtime.context import (
    TerraAgentRunContext,
    current_terraagent_context,
    require_terraagent_context,
)
from terraagent.sandbox.client import TerraAgentSandboxClient
from terraagent.utils.helpers import (
    estimate_message_tokens,
    file_placeholder_text,
    find_legal_message_start,
    image_placeholder_text,
)


class TerraAgentSession(Session):
    """Session whose history replay re-hydrates user media through sandbox-runner."""

    def get_history(
        self,
        max_messages: int = 120,
        *,
        max_tokens: int = 0,
        include_timestamps: bool = False,
    ) -> list[dict[str, Any]]:
        """Return unconsolidated messages for LLM input with vision media re-hydrated."""
        ctx = current_terraagent_context()
        if ctx is None:
            return super().get_history(
                max_messages,
                max_tokens=max_tokens,
                include_timestamps=include_timestamps,
            )

        unconsolidated = self.messages[self.last_consolidated:]
        max_messages = max_messages if max_messages > 0 else 120
        sliced = unconsolidated[-max_messages:]

        for i, message in enumerate(sliced):
            if message.get("role") == "user":
                start = i
                if i > 0 and sliced[i - 1].get("_channel_delivery"):
                    start = i - 1
                sliced = sliced[start:]
                break

        start = find_legal_message_start(sliced)
        if start:
            sliced = sliced[start:]

        out: list[dict[str, Any]] = []
        for message in sliced:
            if message.get("_command"):
                continue
            content = message.get("content", "")
            role = message.get("role")
            if role == "assistant" and isinstance(content, str):
                content = _sanitize_assistant_replay_text(content)
            media = message.get("media")
            if role == "user" and isinstance(media, list) and media:
                paths = [p for p in media if isinstance(p, str) and p]
                vision_paths = filter_vision_refs(paths)
                if vision_paths and isinstance(content, str):
                    blocks = load_session_image_blocks(ctx, vision_paths)
                    content = assemble_user_content_with_media(content, blocks)
                    if isinstance(content, str):
                        breadcrumbs = "\n".join(
                            image_placeholder_text(p) for p in vision_paths
                        )
                        content = f"{content}\n{breadcrumbs}" if content else breadcrumbs
                if isinstance(content, str) and "[Attached files]" not in content:
                    file_crumbs = [
                        file_placeholder_text(p)
                        for p in paths
                        if not is_vision_ref(p) and p not in content
                    ]
                    if file_crumbs:
                        joined = "\n".join(file_crumbs)
                        content = f"{content}\n{joined}" if content.strip() else joined
            if include_timestamps:
                content = self._annotate_message_time(message, content)
            if role == "assistant" and isinstance(content, str) and not content.strip():
                if not any(
                    key in message
                    for key in ("tool_calls", "reasoning_content", "thinking_blocks")
                ):
                    continue
            entry: dict[str, Any] = {"role": message["role"], "content": content}
            for key in ("tool_calls", "tool_call_id", "name", "reasoning_content", "thinking_blocks"):
                if key in message:
                    entry[key] = message[key]
            out.append(entry)

        if max_tokens > 0 and out:
            kept: list[dict[str, Any]] = []
            used = 0
            for message in reversed(out):
                tokens = estimate_message_tokens(message)
                if kept and used + tokens > max_tokens:
                    break
                kept.append(message)
                used += tokens
            kept.reverse()

            first_user = next((i for i, m in enumerate(kept) if m.get("role") == "user"), None)
            if first_user is not None:
                kept = kept[first_user:]
            else:
                recovered_user = next(
                    (i for i in range(len(out) - 1, -1, -1) if out[i].get("role") == "user"),
                    None,
                )
                if recovered_user is not None:
                    kept = out[recovered_user:]

            start = find_legal_message_start(kept)
            if start:
                kept = kept[start:]
            out = kept
        return out


class TerraAgentSessionManager:
    """Session manager whose storage paths come from ``TerraAgentRunContext``."""

    def __init__(self, config: Any, runner_client: TerraAgentSandboxClient | None = None):
        self.config = config
        self._cache: dict[str, Session] = {}
        self._session_paths: dict[str, str] = {}
        self._runner = runner_client or TerraAgentSandboxClient(config)

    def _cache_key(self, key: str) -> str:
        ctx = require_terraagent_context()
        return f"{ctx.sender_id}:{key}"

    @staticmethod
    def _session_payload(session: Session) -> dict[str, Any]:
        return {
            "key": session.key,
            "created_at": session.created_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
            "metadata": session.metadata,
            "messages": session.messages,
        }

    def _get_session_sandbox_path(self, key: str) -> str:
        ctx = require_terraagent_context()
        cache_key = f"{ctx.sender_id}:{key}"
        if cached := self._session_paths.get(cache_key):
            return cached

        # Normal turns already carry the authoritative chat layout.  Unified
        # mode is the one intentional exception: every channel maps to one
        # stable per-user session directory.
        if key == "unified:default":
            chat_component = "default"
        elif ":" not in key:
            # Named internal sessions (for example heartbeat) stay separate
            # from the user-facing chat that triggered their execution.
            chat_component = external_id_path_component(key, label="session_key")
        elif key == ctx.session_key:
            chat_component = ctx.layout.chat_component
        elif ":" in key:
            # Internal callers and tests may address a simple channel:chat key.
            # Complex thread keys are learned only from list_sessions(), whose
            # paths came from sandbox-runner's same-user glob.
            chat_id = key.split(":", 1)[1]
            chat_component = external_id_path_component(chat_id, label="chat_id")
        else:
            # Named internal sessions such as ``heartbeat`` use their safe key
            # as the per-user session directory.
            chat_component = external_id_path_component(key, label="session_key")

        path = f"/workspace/sessions/{chat_component}/history/agent.jsonl"
        self._session_paths[cache_key] = path
        return path

    def context_for_session_info(self, info: dict[str, Any]) -> TerraAgentRunContext:
        """Build a same-user context for one path returned by ``list_sessions``."""
        ctx = require_terraagent_context()
        key = str(info.get("key") or "")
        sandbox_path = str(info.get("path") or "")
        parts = sandbox_path.strip("/").split("/")
        if (
            len(parts) != 5
            or parts[:2] != ["workspace", "sessions"]
            or parts[3:] != ["history", "agent.jsonl"]
        ):
            raise TerraAgentPathError("invalid listed TerraAgent session path")
        chat_component = safe_component(parts[2], label="chat_id")
        if not key:
            raise TerraAgentPathError("listed TerraAgent session has no key")
        key_chat_id = key.split(":", 1)[1] if ":" in key else key
        chat_id = (
            key_chat_id
            if external_id_path_component(key_chat_id, label="chat_id") == chat_component
            else chat_component
        )
        self._session_paths[f"{ctx.sender_id}:{key}"] = sandbox_path
        return TerraAgentRunContext.from_config(
            ctx.config,
            sender_id=ctx.sender_id,
            chat_id=chat_id,
            session_key=key,
        )

    def get_or_create(self, key: str) -> Session:
        cache_key = self._cache_key(key)
        if cache_key in self._cache:
            return self._cache[cache_key]
        session = self._load(key) or TerraAgentSession(key=key)
        self._cache[cache_key] = session
        return session

    def _load(self, key: str) -> Session | None:
        text = self._runner.internal_read_text(
            self._get_session_sandbox_path(key),
            require_terraagent_context(),
        )
        if text is None:
            return None
        try:
            return self._parse_session_text(key, text, repair=False)
        except Exception as e:
            logger.warning("Failed to load TerraAgent session {}: {}", key, e)
            repaired = self._repair(key)
            if repaired is not None:
                logger.info(
                    "Recovered TerraAgent session {} from corrupt file ({} messages)",
                    key,
                    len(repaired.messages),
                )
            return repaired

    def save(self, session: Session, *, fsync: bool = False) -> None:
        ctx = require_terraagent_context()
        content = self._serialize_session(
            session,
            sender_id=ctx.sender_id,
            chat_id=ctx.chat_id,
        )
        self._runner.internal_write_text_atomic(
            self._get_session_sandbox_path(session.key),
            content,
            ctx,
            fsync=fsync,
        )
        self._cache[self._cache_key(session.key)] = session

    def invalidate(self, key: str) -> None:
        ctx = current_terraagent_context()
        if ctx is None:
            for cache_key in [k for k in self._cache if k.endswith(f":{key}")]:
                self._cache.pop(cache_key, None)
            return
        self._cache.pop(f"{ctx.sender_id}:{key}", None)

    def flush_all(self) -> int:
        flushed = 0
        ctx = current_terraagent_context()
        for cache_key, session in list(self._cache.items()):
            if ctx is not None and not cache_key.startswith(f"{ctx.sender_id}:"):
                continue
            try:
                self.save(session, fsync=True)
                flushed += 1
            except Exception:
                logger.warning("Failed to flush TerraAgent session {}", cache_key, exc_info=True)
        return flushed

    def delete_session(self, key: str) -> bool:
        self.invalidate(key)
        ctx = require_terraagent_context()
        store_path = self._get_session_sandbox_path(key)
        history_dir = posixpath.dirname(store_path)
        deleted = False
        for sandbox_path in (
            store_path,
            posixpath.join(history_dir, "transcript.jsonl"),
        ):
            try:
                if self._runner.internal_delete_file(sandbox_path, ctx):
                    deleted = True
            except Exception as e:
                logger.warning("Failed to delete TerraAgent session file {}: {}", sandbox_path, e)
        return deleted

    def read_session_file(self, key: str) -> dict[str, Any] | None:
        if current_terraagent_context() is None:
            return None
        text = self._runner.internal_read_text(
            self._get_session_sandbox_path(key),
            require_terraagent_context(),
        )
        if text is None:
            return None
        try:
            session = self._parse_session_text(key, text, repair=False)
            return self._session_payload(session)
        except Exception as e:
            logger.warning("Failed to read TerraAgent session {}: {}", key, e)
            repaired = self._repair(key)
            return self._session_payload(repaired) if repaired is not None else None

    def list_sessions(self) -> list[dict[str, Any]]:
        ctx = current_terraagent_context()
        if ctx is None:
            return []
        rows: list[dict[str, Any]] = []
        sandbox_paths = self._runner.internal_glob_files(
            "/workspace/sessions/*/history/agent.jsonl",
            ctx,
        )
        for sandbox_path in sandbox_paths:
            fallback_key = self._key_from_sandbox_path(sandbox_path)
            try:
                text = self._runner.internal_read_text(sandbox_path, ctx)
                if not text:
                    continue
                row = self._session_list_payload(fallback_key, text, sandbox_path)
                key = str(row.get("key") or fallback_key)
                self._session_paths[f"{ctx.sender_id}:{key}"] = sandbox_path
                rows.append(row)
            except Exception:
                with suppress(Exception):
                    repaired = self._repair(fallback_key)
                    if repaired:
                        rows.append(self._session_payload(repaired))
        return sorted(rows, key=lambda x: x.get("updated_at", ""), reverse=True)

    def _repair(self, key: str) -> Session | None:
        text = self._runner.internal_read_text(
            self._get_session_sandbox_path(key),
            require_terraagent_context(),
        )
        if text is None:
            return None
        try:
            return self._parse_session_text(key, text, repair=True)
        except Exception as e:
            logger.warning("TerraAgent repair failed for session {}: {}", key, e)
            return None

    @staticmethod
    def _serialize_session(
        session: Session,
        *,
        sender_id: str | None = None,
        chat_id: str | None = None,
    ) -> str:
        metadata_line = {
            "_type": "metadata",
            "key": session.key,
            "created_at": session.created_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
            "metadata": session.metadata,
            "last_consolidated": session.last_consolidated,
        }
        if sender_id:
            metadata_line["sender_id"] = sender_id
        if chat_id:
            metadata_line["chat_id"] = chat_id
        lines = [json.dumps(metadata_line, ensure_ascii=False)]
        lines.extend(json.dumps(msg, ensure_ascii=False) for msg in session.messages)
        return "\n".join(lines) + "\n"

    @staticmethod
    def _parse_session_text(key: str, text: str, *, repair: bool) -> Session:
        messages: list[dict[str, Any]] = []
        metadata: dict[str, Any] = {}
        parsed_key = key
        created_at: datetime | None = None
        updated_at: datetime | None = None
        last_consolidated = 0
        skipped = 0
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                if repair:
                    skipped += 1
                    continue
                raise
            if data.get("_type") == "metadata":
                stored_key = data.get("key")
                if isinstance(stored_key, str) and stored_key.strip():
                    parsed_key = stored_key
                metadata = data.get("metadata", {})
                if data.get("created_at"):
                    with suppress(ValueError, TypeError):
                        created_at = datetime.fromisoformat(data["created_at"])
                if data.get("updated_at"):
                    with suppress(ValueError, TypeError):
                        updated_at = datetime.fromisoformat(data["updated_at"])
                last_consolidated = data.get("last_consolidated", 0)
            else:
                messages.append(data)
        if repair and skipped:
            logger.warning("Skipped {} corrupt lines in TerraAgent session {}", skipped, key)
        if repair and not messages and not metadata:
            raise ValueError("no recoverable session content")
        return TerraAgentSession(
            key=parsed_key,
            messages=messages,
            created_at=created_at or datetime.now(),
            updated_at=updated_at or datetime.now(),
            metadata=metadata,
            last_consolidated=last_consolidated,
        )

    @staticmethod
    def _key_from_sandbox_path(sandbox_path: str) -> str:
        # /workspace/sessions/{chat_id}/history/agent.jsonl -> websocket:{chat_id}
        parts = sandbox_path.strip("/").split("/")
        if len(parts) >= 3 and parts[0] == "workspace" and parts[1] == "sessions":
            chat_id = parts[2]
            return session_key_for_chat(chat_id)
        filename = posixpath.basename(sandbox_path)
        stem = filename[:-6] if filename.endswith(".jsonl") else filename
        return stem.replace("_", ":", 1)

    @staticmethod
    def _session_list_payload(key: str, text: str, sandbox_path: str) -> dict[str, Any]:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            raise ValueError("empty session file")
        data = json.loads(lines[0])
        if data.get("_type") != "metadata":
            raise ValueError("missing metadata line")
        preview = ""
        fallback_preview = ""
        for line in lines[1:]:
            item = json.loads(line)
            if item.get("_type") == "metadata":
                continue
            text_preview = _message_preview_text(item)
            if not text_preview:
                continue
            if item.get("role") == "user":
                preview = text_preview
                break
            if not fallback_preview and item.get("role") == "assistant":
                fallback_preview = text_preview
        metadata = data.get("metadata") or {}
        return {
            "key": data.get("key") or key,
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
            "title": metadata.get("title", "") if isinstance(metadata, dict) else "",
            "preview": preview or fallback_preview,
            "path": sandbox_path,
        }
