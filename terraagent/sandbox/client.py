"""Client and local test backend for TerraAgent sandbox-runner."""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import AsyncIterable
from pathlib import Path
from typing import Any

from terraagent.runtime.context import TerraAgentRunContext
from terraagent.runtime.user_workspace import (
    TerraAgentPathError,
    assert_internal_gateway_media_path,
    assert_internal_history_path,
    assert_internal_read_text_path,
    assert_internal_write_text_path,
    resolve_model_sandbox_path,
)
from terraagent.sandbox.internal_storage import atomic_write_text, snapshot_text_file
from terraagent.sandbox.python import run_sandbox_python
from terraagent.sandbox.shell import (
    SandboxExecPolicy,
    exec_policy_from_config,
    run_sandbox_shell,
)
from terraagent.utils.helpers import truncate_text


class TerraAgentSandboxError(RuntimeError):
    """Raised when sandbox-runner rejects or fails a request."""


class TerraAgentSandboxClient:
    """Small HTTP/JSON client for production, with a local backend for tests."""

    def __init__(self, config: Any, *, tools_config: Any | None = None):
        self.config = config
        self.mode = getattr(config, "sandbox_runner_mode", "http")
        self.url = str(getattr(config, "sandbox_runner_url", "") or "").rstrip("/")
        self._exec_policy = exec_policy_from_config(tools_config or config)

    async def run(
        self,
        operation: str,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> Any:
        if self.mode == "local":
            return await _LocalSandboxBackend.run(operation, arguments, context)
        return await self._run_http(operation, arguments, context)

    def internal_read_text(self, sandbox_path: str, context: TerraAgentRunContext) -> str | None:
        """Read internal TerraAgent state through the runner boundary."""
        return self._run_internal("read_text", {"path": sandbox_path}, context)

    def internal_ensure_user_profile(
        self,
        context: TerraAgentRunContext,
    ) -> dict[str, bool]:
        """Idempotently initialize SOUL.md and USER.md for the bound user."""
        result = self._run_internal("ensure_user_profile", {}, context)
        if not isinstance(result, dict):
            raise TerraAgentSandboxError("ensure_user_profile returned unexpected type")
        return {str(key): bool(value) for key, value in result.items()}

    def internal_read_user_profile(
        self,
        target: str,
        context: TerraAgentRunContext,
    ) -> str:
        """Read one typed profile file for the bound user."""
        result = self._run_internal("read_user_profile", {"target": target}, context)
        if not isinstance(result, str):
            raise TerraAgentSandboxError("read_user_profile returned unexpected type")
        return result

    def internal_edit_user_profile(
        self,
        target: str,
        *,
        old_text: str,
        new_text: str,
        context: TerraAgentRunContext,
    ) -> dict[str, int | str]:
        """Apply one exact typed profile edit for the bound user."""
        result = self._run_internal(
            "edit_user_profile",
            {"target": target, "old_text": old_text, "new_text": new_text},
            context,
        )
        if not isinstance(result, dict):
            raise TerraAgentSandboxError("edit_user_profile returned unexpected type")
        return result

    def internal_snapshot_text_file(
        self,
        sandbox_path: str,
        context: TerraAgentRunContext,
        *,
        max_bytes: int = 2 * 1024 * 1024,
    ) -> dict[str, Any]:
        """Read bounded text metadata for a writable model file via sandbox-runner."""
        result = self._run_internal(
            "snapshot_text_file",
            {"path": sandbox_path, "max_bytes": max_bytes},
            context,
        )
        if not isinstance(result, dict):
            raise TerraAgentSandboxError("snapshot_text_file returned unexpected type")
        return result

    def internal_write_text_atomic(
        self,
        sandbox_path: str,
        content: str,
        context: TerraAgentRunContext,
        *,
        fsync: bool = False,
    ) -> None:
        """Atomically write internal TerraAgent state through the runner boundary."""
        self._run_internal(
            "write_text_atomic",
            {"path": sandbox_path, "content": content, "fsync": bool(fsync)},
            context,
        )

    def internal_append_jsonl(
        self,
        sandbox_path: str,
        record: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> None:
        """Append one JSONL record to internal TerraAgent state through the runner boundary."""
        self._run_internal("append_jsonl", {"path": sandbox_path, "record": record}, context)

    def internal_delete_file(self, sandbox_path: str, context: TerraAgentRunContext) -> bool:
        """Delete an internal TerraAgent file through the runner boundary."""
        return bool(self._run_internal("delete_file", {"path": sandbox_path}, context))

    def internal_stat_file(self, sandbox_path: str, context: TerraAgentRunContext) -> dict[str, Any]:
        """Stat an internal TerraAgent file without reading its contents."""
        result = self._run_internal("stat_file", {"path": sandbox_path}, context)
        if not isinstance(result, dict):
            raise TerraAgentSandboxError("stat_file returned unexpected type")
        return result

    def internal_list_jsonl_files(
        self,
        sandbox_dir: str,
        context: TerraAgentRunContext,
    ) -> list[str]:
        """List JSONL files under an internal TerraAgent directory through the runner boundary."""
        result = self._run_internal("list_jsonl_files", {"path": sandbox_dir}, context)
        return [str(item) for item in result or []]

    def internal_list_user_skill_names(
        self,
        context: TerraAgentRunContext,
    ) -> list[str]:
        """List user skill directory names under /workspace/skills/."""
        result = self._run_internal("list_user_skill_names", {}, context)
        return [str(item) for item in result or []]

    def internal_list_public_skill_names(
        self,
        context: TerraAgentRunContext,
    ) -> list[str]:
        """List shared public skill directory names under /workspace/public/skills/."""
        result = self._run_internal("list_public_skill_names", {}, context)
        return [str(item) for item in result or []]

    def internal_list_recent_session_targets(
        self,
        context: TerraAgentRunContext,
        *,
        limit: int = 20,
    ) -> list[dict[str, str]]:
        """List recent routable sessions across users (gateway internal only)."""
        result = self._run_internal(
            "list_recent_session_targets",
            {"limit": int(limit)},
            context,
        )
        if not isinstance(result, list):
            raise TerraAgentSandboxError(
                "list_recent_session_targets returned unexpected type"
            )
        return [
            {str(key): str(value) for key, value in item.items()}
            for item in result
            if isinstance(item, dict)
        ]

    def internal_glob_files(self, pattern: str, context: TerraAgentRunContext) -> list[str]:
        """Glob sandbox paths under the current user workspace (internal only)."""
        return [str(item) for item in self._run_internal("glob_files", {"pattern": pattern}, context) or []]

    def internal_read_bytes(self, sandbox_path: str, context: TerraAgentRunContext) -> bytes | None:
        """Read binary session media through the runner boundary."""
        result = self._run_internal("read_bytes", {"path": sandbox_path}, context)
        if result is None:
            return None
        if isinstance(result, str):
            return base64.b64decode(result.encode("ascii"))
        if isinstance(result, (bytes, bytearray)):
            return bytes(result)
        raise TerraAgentSandboxError("read_bytes returned unexpected type")

    def internal_write_bytes_atomic(
        self,
        sandbox_path: str,
        content: bytes,
        context: TerraAgentRunContext,
    ) -> None:
        """Atomically write binary session media through the runner boundary."""
        self._run_internal(
            "write_bytes_atomic",
            {
                "path": sandbox_path,
                "content_b64": base64.b64encode(content).decode("ascii"),
            },
            context,
        )

    async def stream_write_media(
        self,
        sandbox_path: str,
        chunks: AsyncIterable[bytes],
        context: TerraAgentRunContext,
        *,
        max_bytes: int,
    ) -> dict[str, Any]:
        """Stream a binary session media file through the runner boundary."""
        if self.mode == "local":
            raw = bytearray()
            async for chunk in chunks:
                if not chunk:
                    continue
                raw.extend(chunk)
                if len(raw) > max_bytes:
                    raise TerraAgentSandboxError("uploaded file is too large")
            if not raw:
                raise TerraAgentSandboxError("uploaded file is empty")
            _LocalSandboxBackend.run_internal(
                "write_bytes_atomic",
                {
                    "path": sandbox_path,
                    "content_b64": base64.b64encode(bytes(raw)).decode("ascii"),
                },
                context,
            )
            return {"size": len(raw)}
        return await self._stream_write_media_http(
            sandbox_path,
            chunks,
            context,
            max_bytes=max_bytes,
        )

    def _run_internal(
        self,
        operation: str,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> Any:
        if self.mode == "local":
            return _LocalSandboxBackend.run_internal(operation, arguments, context)
        return self._run_http_sync(operation, arguments, context, internal=True)

    async def _stream_write_media_http(
        self,
        sandbox_path: str,
        chunks: AsyncIterable[bytes],
        context: TerraAgentRunContext,
        *,
        max_bytes: int,
    ) -> dict[str, Any]:
        if not self.url:
            raise TerraAgentSandboxError("sandbox_runner_url is required")
        try:
            import aiohttp
        except ImportError as exc:
            raise TerraAgentSandboxError("aiohttp is required for sandbox-runner HTTP mode") from exc

        params = {
            "path": sandbox_path,
            "sender_id": context.sender_id,
            "chat_id": context.chat_id,
            "session_key": context.session_key,
            "max_bytes": str(max_bytes),
        }
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=None)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(f"{self.url}/v1/files/write", params=params, data=chunks) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    raise TerraAgentSandboxError(str(data.get("error") or data))
        if not data.get("ok", True):
            raise TerraAgentSandboxError(str(data.get("error") or "sandbox-runner failed"))
        result = data.get("result")
        if not isinstance(result, dict):
            raise TerraAgentSandboxError("stream write returned unexpected type")
        return result

    async def _run_http(
        self,
        operation: str,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> Any:
        if not self.url:
            raise TerraAgentSandboxError("sandbox_runner_url is required")
        try:
            import aiohttp
        except ImportError as exc:
            raise TerraAgentSandboxError("aiohttp is required for sandbox-runner HTTP mode") from exc

        payload = self._payload(operation, arguments, context, internal=False)
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{self.url}/v1/run", json=payload, timeout=120) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    raise TerraAgentSandboxError(str(data.get("error") or data))
        if not data.get("ok", True):
            raise TerraAgentSandboxError(str(data.get("error") or "sandbox-runner failed"))
        return data.get("result")

    def _run_http_sync(
        self,
        operation: str,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
        *,
        internal: bool,
    ) -> Any:
        if not self.url:
            raise TerraAgentSandboxError("sandbox_runner_url is required")
        payload = self._payload(operation, arguments, context, internal=internal)
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"{self.url}/v1/run",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise TerraAgentSandboxError(detail or str(exc)) from exc
        except Exception as exc:
            raise TerraAgentSandboxError(str(exc)) from exc
        if not data.get("ok", True):
            raise TerraAgentSandboxError(str(data.get("error") or "sandbox-runner failed"))
        return data.get("result")

    def _payload(
        self,
        operation: str,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
        *,
        internal: bool,
    ) -> dict[str, Any]:
        payload = {
            "operation": operation,
            "arguments": arguments,
            "internal": internal,
            "sender_id": context.sender_id,
            "chat_id": context.chat_id,
            "session_key": context.session_key,
            "mounts": {
                "workspace": str(context.layout.user_workspace_root),
                "public_datasets": str(context.layout.public_datasets_root),
            },
            "cwd": context.layout.sandbox_session_root,
        }
        if operation in ("exec_shell", "exec_python"):
            payload["exec_policy"] = self._exec_policy.to_payload()
        return payload


class _LocalSandboxBackend:
    """Development/test backend that applies the same model path policy locally."""

    # Noise directories skipped during recursive listing (mirrors upstream ListDirTool).
    # "history"/"tool_results" are internal session state the model is denylisted from
    # reading; recursive listing must not leak their contents either.
    _IGNORE_DIRS = {
        ".git", "node_modules", "__pycache__", ".venv", "venv",
        "dist", "build", ".tox", ".mypy_cache", ".pytest_cache",
        ".ruff_cache", ".coverage", "htmlcov",
        "history", "tool_results",
    }

    @classmethod
    async def run(
        cls,
        operation: str,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> Any:
        handlers = {
            "read_file": cls._read_file,
            "write_file": cls._write_file,
            "edit_file": cls._edit_file,
            "list_dir": cls._list_dir,
            "glob": cls._glob,
            "grep": cls._grep,
            "exec_shell": cls._exec_shell,
            "exec_python": cls._exec_python,
            "notebook_edit": cls._notebook_edit,
        }
        handler = handlers.get(operation)
        if handler is None:
            raise TerraAgentSandboxError(f"unsupported sandbox operation: {operation}")
        return await handler(arguments, context)

    @classmethod
    def run_internal(
        cls,
        operation: str,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> Any:
        handlers = {
            "ensure_user_profile": cls._internal_ensure_user_profile,
            "read_user_profile": cls._internal_read_user_profile,
            "edit_user_profile": cls._internal_edit_user_profile,
            "snapshot_text_file": cls._internal_snapshot_text_file,
            "read_text": cls._internal_read_text,
            "read_bytes": cls._internal_read_bytes,
            "stat_file": cls._internal_stat_file,
            "write_text_atomic": cls._internal_write_text_atomic,
            "write_bytes_atomic": cls._internal_write_bytes_atomic,
            "append_jsonl": cls._internal_append_jsonl,
            "delete_file": cls._internal_delete_file,
            "list_jsonl_files": cls._internal_list_jsonl_files,
            "glob_files": cls._internal_glob_files,
            "list_user_skill_names": cls._internal_list_user_skill_names,
            "list_public_skill_names": cls._internal_list_public_skill_names,
            "list_recent_session_targets": cls._internal_list_recent_session_targets,
        }
        handler = handlers.get(operation)
        if handler is None:
            raise TerraAgentSandboxError(f"unsupported internal sandbox operation: {operation}")
        return handler(arguments, context)

    @staticmethod
    def _profile_max_chars(context: TerraAgentRunContext) -> int:
        return int(getattr(context.config, "profile_max_chars", 16_000) or 16_000)

    @classmethod
    def _internal_ensure_user_profile(
        cls,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> dict[str, bool]:
        from terraagent.profile.storage import ensure_user_profile

        if arguments:
            raise TerraAgentPathError("ensure_user_profile does not accept arguments")
        return ensure_user_profile(
            context.layout.user_workspace_root,
            max_chars=cls._profile_max_chars(context),
        )

    @classmethod
    def _internal_read_user_profile(
        cls,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> str:
        from terraagent.profile.storage import read_user_profile

        if set(arguments) != {"target"}:
            raise TerraAgentPathError("read_user_profile accepts only target")
        return read_user_profile(
            context.layout.user_workspace_root,
            str(arguments.get("target") or ""),
            max_chars=cls._profile_max_chars(context),
        )

    @classmethod
    def _internal_edit_user_profile(
        cls,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> dict[str, int | str]:
        from terraagent.profile.storage import edit_user_profile

        if set(arguments) != {"target", "old_text", "new_text"}:
            raise TerraAgentPathError(
                "edit_user_profile accepts only target, old_text, and new_text"
            )
        return edit_user_profile(
            context.layout.user_workspace_root,
            str(arguments.get("target") or ""),
            old_text=arguments.get("old_text"),
            new_text=arguments.get("new_text"),
            max_chars=cls._profile_max_chars(context),
        )

    @staticmethod
    def _internal_snapshot_text_file(
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> dict[str, Any]:
        if set(arguments) != {"path", "max_bytes"}:
            raise TerraAgentPathError("snapshot_text_file accepts only path and max_bytes")
        max_bytes = int(arguments.get("max_bytes") or 0)
        if max_bytes < 1 or max_bytes > 4 * 1024 * 1024:
            raise TerraAgentPathError("snapshot_text_file max_bytes is out of range")
        resolved = resolve_model_sandbox_path(
            str(arguments.get("path") or ""),
            context.layout,
            access="write",
            enforce_current_chat_id_only=bool(
                getattr(context.config, "enforce_current_chat_id_only", True)
            ),
        )
        return snapshot_text_file(
            resolved.host_path,
            sandbox_path=resolved.sandbox_path,
            max_bytes=max_bytes,
        )

    @staticmethod
    def _resolve(
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
        *,
        access: str = "read",
        key: str = "path",
    ):
        return resolve_model_sandbox_path(
            str(arguments.get(key) or "."),
            context.layout,
            access=access,  # type: ignore[arg-type]
            enforce_current_chat_id_only=bool(
                getattr(context.config, "enforce_current_chat_id_only", True)
            ),
        )

    @staticmethod
    def _resolve_internal_path(path: str, context: TerraAgentRunContext) -> Path:
        sandbox_path = str(path or "").replace("\\", "/").strip()
        if not sandbox_path.startswith("/workspace/") and sandbox_path != "/workspace":
            raise TerraAgentPathError("internal path must be inside /workspace")
        if sandbox_path == "/workspace/public/skills" or sandbox_path.startswith(
            "/workspace/public/skills/"
        ):
            rel = sandbox_path.removeprefix("/workspace/public/skills").lstrip("/")
            return context.layout.public_skills_dir / rel if rel else context.layout.public_skills_dir
        if sandbox_path == "/workspace/skills" or sandbox_path.startswith("/workspace/skills/"):
            rel = sandbox_path.removeprefix("/workspace/").lstrip("/")
            return context.layout.user_workspace_root / rel
        if not (
            sandbox_path == "/workspace/sessions"
            or sandbox_path.startswith("/workspace/sessions/")
        ):
            raise TerraAgentPathError("internal TerraAgent I/O is limited to /workspace/sessions")
        rel = sandbox_path.removeprefix("/workspace/").lstrip("/")
        return context.layout.user_workspace_root / rel

    @staticmethod
    def _validate_internal_read_text_path(sandbox_path: str, context: TerraAgentRunContext) -> None:
        assert_internal_read_text_path(sandbox_path, context.layout)

    @staticmethod
    def _validate_internal_write_text_path(sandbox_path: str, context: TerraAgentRunContext) -> None:
        assert_internal_write_text_path(sandbox_path, context.layout)

    @staticmethod
    def _validate_internal_history_path(sandbox_path: str, context: TerraAgentRunContext) -> None:
        assert_internal_history_path(sandbox_path, context.layout)

    @staticmethod
    def _validate_internal_media_path(
        sandbox_path: str,
        context: TerraAgentRunContext,
        *,
        access: str,
    ) -> None:
        assert_internal_gateway_media_path(
            sandbox_path,
            context.layout,
            access="write" if access == "write" else "read",
        )

    @staticmethod
    def _to_sandbox_path(path: Path, context: TerraAgentRunContext) -> str:
        rel = path.relative_to(context.layout.user_workspace_root).as_posix()
        return f"/workspace/{rel}"

    @staticmethod
    def _host_path_to_sandbox_path(file_path: Path, context: TerraAgentRunContext) -> str:
        """Map a host file path to the model-facing /workspace/... sandbox path."""
        layout = context.layout
        resolved = file_path.resolve()
        mappings = (
            (layout.session_root, layout.sandbox_session_root),
            (layout.public_datasets_root, "/workspace/public/datasets"),
            (layout.user_skills_dir, layout.sandbox_user_skills_dir),
        )
        for host_root, sandbox_root in mappings:
            try:
                rel = resolved.relative_to(host_root.resolve()).as_posix()
            except ValueError:
                continue
            if not rel:
                return sandbox_root
            return f"{sandbox_root.rstrip('/')}/{rel}"
        return _LocalSandboxBackend._to_sandbox_path(resolved, context)

    @classmethod
    def _internal_read_text(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> str | None:
        sandbox_path = str(arguments.get("path") or "")
        cls._validate_internal_read_text_path(sandbox_path, context)
        path = cls._resolve_internal_path(sandbox_path, context)
        if not path.exists():
            return None
        if not path.is_file():
            raise TerraAgentPathError("internal path is not a file")
        return path.read_text(encoding="utf-8")

    @classmethod
    def _internal_read_bytes(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> bytes | None:
        sandbox_path = str(arguments.get("path") or "")
        cls._validate_internal_media_path(sandbox_path, context, access="read")
        path = cls._resolve_internal_path(sandbox_path, context)
        if not path.exists():
            return None
        if not path.is_file():
            raise TerraAgentPathError("internal path is not a file")
        return path.read_bytes()

    @classmethod
    def _internal_stat_file(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> dict[str, Any]:
        sandbox_path = str(arguments.get("path") or "")
        cls._validate_internal_media_path(sandbox_path, context, access="read")
        path = cls._resolve_internal_path(sandbox_path, context)
        if not path.exists():
            return {"exists": False, "is_file": False, "size": None}
        if not path.is_file():
            return {"exists": True, "is_file": False, "size": None}
        return {"exists": True, "is_file": True, "size": path.stat().st_size}

    @classmethod
    def _internal_write_text_atomic(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> None:
        sandbox_path = str(arguments.get("path") or "")
        cls._validate_internal_write_text_path(sandbox_path, context)
        path = cls._resolve_internal_path(sandbox_path, context)
        content = str(arguments.get("content") or "")
        fsync = bool(arguments.get("fsync"))
        atomic_write_text(path, content, fsync=fsync)
        return None

    @classmethod
    def _internal_write_bytes_atomic(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> None:
        sandbox_path = str(arguments.get("path") or "")
        cls._validate_internal_media_path(sandbox_path, context, access="write")
        path = cls._resolve_internal_path(sandbox_path, context)
        raw_b64 = str(arguments.get("content_b64") or "")
        if not raw_b64:
            raise TerraAgentPathError("write_bytes_atomic requires content_b64")
        content = base64.b64decode(raw_b64.encode("ascii"))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        try:
            tmp_path.write_bytes(content)
            os.replace(tmp_path, path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return None

    @classmethod
    def _internal_append_jsonl(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> None:
        sandbox_path = str(arguments.get("path") or "")
        cls._validate_internal_history_path(sandbox_path, context)
        path = cls._resolve_internal_path(sandbox_path, context)
        record = arguments.get("record")
        if not isinstance(record, dict):
            raise TerraAgentPathError("append_jsonl record must be an object")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return None

    @classmethod
    def _internal_delete_file(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> bool:
        sandbox_path = str(arguments.get("path") or "")
        try:
            cls._validate_internal_write_text_path(sandbox_path, context)
        except TerraAgentPathError:
            cls._validate_internal_media_path(sandbox_path, context, access="read")
        path = cls._resolve_internal_path(sandbox_path, context)
        if not path.exists():
            return False
        if not path.is_file():
            raise TerraAgentPathError("internal path is not a file")
        path.unlink()
        return True

    @classmethod
    def _internal_glob_files(
        cls,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> list[str]:
        pattern = str(arguments.get("pattern") or "").replace("\\", "/").strip()
        if not pattern.startswith("/workspace/sessions/"):
            raise TerraAgentPathError("glob_files pattern must be under /workspace/sessions/")
        # Only allow listing agent sessions for the bound user tree.
        rel_glob = pattern.removeprefix("/workspace/").lstrip("/")
        host_root = context.layout.user_workspace_root
        matches: list[str] = []
        for path in sorted(host_root.glob(rel_glob)):
            if not path.is_file():
                continue
            rel = path.relative_to(host_root).as_posix()
            matches.append(f"/workspace/{rel}")
        return matches

    @classmethod
    def _internal_list_jsonl_files(
        cls,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> list[str]:
        path = cls._resolve_internal_path(str(arguments.get("path") or ""), context)
        if not path.exists():
            return []
        if not path.is_dir():
            raise TerraAgentPathError("internal path is not a directory")
        return [
            cls._to_sandbox_path(child, context)
            for child in sorted(path.glob("*.jsonl"), key=lambda p: p.name.lower())
            if child.is_file()
        ]

    @classmethod
    def _internal_list_user_skill_names(
        cls,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> list[str]:
        _ = arguments
        skills_dir = context.layout.user_skills_dir
        if not skills_dir.exists():
            return []
        return sorted(
            entry.name
            for entry in skills_dir.iterdir()
            if entry.is_dir() and (entry / "SKILL.md").is_file()
        )

    @classmethod
    def _internal_list_public_skill_names(
        cls,
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> list[str]:
        _ = arguments
        skills_dir = context.layout.public_skills_dir
        if not skills_dir.exists():
            return []
        return sorted(
            entry.name
            for entry in skills_dir.iterdir()
            if entry.is_dir() and (entry / "SKILL.md").is_file()
        )

    @staticmethod
    def _internal_list_recent_session_targets(
        arguments: dict[str, Any],
        context: TerraAgentRunContext,
    ) -> list[dict[str, str]]:
        from terraagent.session.targets import list_recent_session_targets

        if set(arguments) != {"limit"}:
            raise TerraAgentPathError(
                "list_recent_session_targets accepts only limit"
            )
        return list_recent_session_targets(
            Path(getattr(context.config, "data_root", "")),
            limit=int(arguments.get("limit") or 0),
        )

    @classmethod
    async def _read_file(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> str:
        resolved = cls._resolve(arguments, context)
        path = resolved.host_path
        offset = max(1, int(arguments.get("offset") or 1))
        limit = max(1, min(5000, int(arguments.get("limit") or 2000)))
        if not path.exists():
            return f"Error: File not found: {resolved.sandbox_path}"
        if not path.is_file():
            return f"Error: Not a file: {resolved.sandbox_path}"
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8").replace("\r\n", "\n")
        except UnicodeDecodeError:
            return "Error: Cannot read binary file with local TerraAgent sandbox backend"
        lines = text.splitlines()
        if not lines:
            return f"(Empty file: {resolved.sandbox_path})"
        start = offset - 1
        if start >= len(lines):
            return f"Error: offset {offset} is beyond end of file ({len(lines)} lines)"
        end = min(start + limit, len(lines))
        body = "\n".join(f"{idx + 1}| {line}" for idx, line in enumerate(lines[start:end], start))
        suffix = (
            f"\n\n(Showing lines {offset}-{end} of {len(lines)}. Use offset={end + 1} to continue.)"
            if end < len(lines)
            else f"\n\n(End of file - {len(lines)} lines total)"
        )
        return truncate_text(body + suffix, 128_000)

    @classmethod
    async def _write_file(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> str:
        resolved = cls._resolve(arguments, context, access="write")
        content = str(arguments.get("content") or "")
        resolved.host_path.parent.mkdir(parents=True, exist_ok=True)
        resolved.host_path.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} chars to {resolved.sandbox_path}"

    @classmethod
    async def _edit_file(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> str:
        resolved = cls._resolve(arguments, context, access="write")
        old = str(arguments.get("old_string") or "")
        new = str(arguments.get("new_string") or "")
        if not old:
            return "Error: old_string is required"
        if not resolved.host_path.exists():
            return f"Error: File not found: {resolved.sandbox_path}"
        text = resolved.host_path.read_text(encoding="utf-8")
        count = text.count(old)
        if count == 0:
            return "Error: old_string not found"
        if count > 1 and not arguments.get("replace_all"):
            return "Error: old_string appears multiple times; set replace_all=true"
        replace_all = bool(arguments.get("replace_all"))
        updated = text.replace(old, new, -1 if replace_all else 1)
        resolved.host_path.write_text(updated, encoding="utf-8")
        return f"Edited {resolved.sandbox_path}"

    @classmethod
    async def _list_dir(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> str:
        resolved = cls._resolve(arguments, context)
        if not resolved.host_path.exists():
            return f"Error: Directory not found: {resolved.sandbox_path}"
        if not resolved.host_path.is_dir():
            return f"Error: Not a directory: {resolved.sandbox_path}"
        max_entries = max(1, int(arguments.get("max_entries") or 1000))
        if not arguments.get("recursive"):
            entries = []
            for child in sorted(
                resolved.host_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())
            ):
                suffix = "/" if child.is_dir() else ""
                entries.append(child.name + suffix)
            if not entries:
                return "(empty directory)"
            return cls._format_listing(entries, max_entries)

        depth_raw = arguments.get("depth")
        # Default recursive depth to 3 so models get a useful overview in one call
        # instead of paging through the entire subtree; explicit depth still overrides.
        depth = max(1, int(depth_raw)) if depth_raw is not None else 3
        root = resolved.host_path
        items: list[str] = []
        total = 0
        for child in sorted(root.rglob("*")):
            rel = child.relative_to(root)
            if any(part in cls._IGNORE_DIRS for part in rel.parts):
                continue
            if depth is not None and len(rel.parts) > depth:
                continue
            total += 1
            if len(items) < max_entries:
                items.append(rel.as_posix() + ("/" if child.is_dir() else ""))
        if total == 0:
            return "(empty directory)"
        result = "\n".join(items)
        if total > max_entries:
            result += f"\n\n(truncated, showing first {max_entries} of {total} entries)"
        return result

    @staticmethod
    def _format_listing(entries: list[str], max_entries: int) -> str:
        total = len(entries)
        shown = entries[:max_entries]
        result = "\n".join(shown)
        if total > max_entries:
            result += f"\n\n(truncated, showing first {max_entries} of {total} entries)"
        return result

    @classmethod
    async def _glob(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> str:
        pattern = str(arguments.get("pattern") or "").replace("\\", "/").strip()
        if not pattern:
            return "Error: pattern is required"
        if pattern.startswith("/"):
            return "Error: pattern must be relative (do not start with '/')"
        if ".." in pattern.split("/"):
            return "Error: pattern must not contain '..'"
        resolved = cls._resolve(arguments, context)
        if not resolved.host_path.exists():
            return f"Error: Directory not found: {resolved.sandbox_path}"
        if not resolved.host_path.is_dir():
            return f"Error: Not a directory: {resolved.sandbox_path}"
        max_entries = max(1, int(arguments.get("max_entries") or 200))
        matches: list[str] = []
        total = 0
        for match in sorted(resolved.host_path.glob(pattern)):
            total += 1
            if len(matches) < max_entries:
                sandbox_path = cls._host_path_to_sandbox_path(match, context)
                matches.append(sandbox_path + ("/" if match.is_dir() else ""))
        if total == 0:
            return "No matches"
        result = "\n".join(matches)
        if total > max_entries:
            result += f"\n\n(truncated, showing first {max_entries} of {total} entries)"
        return result

    @classmethod
    async def _grep(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> str:
        resolved = cls._resolve(arguments, context)
        pattern = str(arguments.get("pattern") or "")
        if not pattern:
            return "Error: pattern is required"
        flags = re.IGNORECASE if arguments.get("case_insensitive") else 0
        regex = re.compile(re.escape(pattern) if arguments.get("fixed_strings") else pattern, flags)
        root = resolved.host_path
        files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file()]
        hits: list[str] = []
        head_limit = max(0, min(1000, int(arguments.get("head_limit") or 250)))
        for file_path in files:
            with open(file_path, encoding="utf-8", errors="ignore") as f:
                for line_no, line in enumerate(f, 1):
                    if regex.search(line):
                        sandbox_path = cls._host_path_to_sandbox_path(file_path, context)
                        hits.append(f"{sandbox_path}:{line_no}: {line.rstrip()}")
                        if len(hits) >= head_limit:
                            return "\n".join(hits)
        return "\n".join(hits) if hits else "No matches"

    @classmethod
    async def _exec_shell(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> str:
        policy = getattr(context.config, "exec_policy", None)
        if not isinstance(policy, SandboxExecPolicy):
            policy = exec_policy_from_config(context.config)
        return await run_sandbox_shell(
            str(arguments.get("command") or ""),
            context.layout,
            timeout=int(arguments.get("timeout") or 60),
            working_dir=str(arguments.get("working_dir")) if arguments.get("working_dir") else None,
            policy=policy,
            enforce_current_chat_id_only=bool(
                getattr(context.config, "enforce_current_chat_id_only", True)
            ),
        )

    @classmethod
    async def _exec_python(cls, arguments: dict[str, Any], context: TerraAgentRunContext) -> str:
        policy = getattr(context.config, "exec_policy", None)
        if not isinstance(policy, SandboxExecPolicy):
            policy = exec_policy_from_config(context.config)
        code = arguments.get("code")
        script = arguments.get("script_path")
        return await run_sandbox_python(
            layout=context.layout,
            code=str(code) if code is not None else None,
            script_path=str(script) if script else None,
            timeout=int(arguments.get("timeout") or 60),
            policy=policy,
            enforce_current_chat_id_only=bool(
                getattr(context.config, "enforce_current_chat_id_only", True)
            ),
        )

    @staticmethod
    async def _notebook_edit(arguments: dict[str, Any], context: TerraAgentRunContext) -> str:
        _ = arguments, context
        raise TerraAgentPathError("notebook_edit requires the production sandbox-runner backend")
