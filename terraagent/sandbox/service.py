"""HTTP service for TerraAgent sandbox-runner."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import web

from terraagent.runtime.user_workspace import (
    TerraAgentPathError,
    assert_internal_gateway_media_path,
    assert_internal_history_path,
    assert_internal_read_text_path,
    assert_internal_write_text_path,
    resolve_model_sandbox_path,
    resolve_terraagent_paths,
)
from terraagent.sandbox.client import TerraAgentSandboxError
from terraagent.sandbox.internal_storage import atomic_write_text, snapshot_text_file

_EXECUTOR_KEY = web.AppKey("terraagent_executor", Any)


@dataclass(frozen=True, slots=True)
class TerraAgentSandboxServiceConfig:
    host_data_root: Path
    sandbox_image: str
    docker_binary: str = "docker"
    bind_user: str = "1000:1000"
    request_timeout_s: int = 120
    sandbox_cpus: str = "1"
    sandbox_memory: str = "1g"
    sandbox_pids_limit: str = "256"
    enforce_current_chat_id_only: bool = True
    profile_max_chars: int = 16_000

    @classmethod
    def from_env(cls) -> "TerraAgentSandboxServiceConfig":
        return cls(
            host_data_root=Path(
                os.environ.get("TERRAAGENT_HOST_DATA_ROOT", "/data2/public/TerraAgent")
            ),
            sandbox_image=os.environ.get("TERRAAGENT_SANDBOX_IMAGE", "terra-agent-sandbox:latest"),
            docker_binary=os.environ.get("TERRAAGENT_DOCKER_BINARY", "docker"),
            bind_user=os.environ.get("TERRAAGENT_SANDBOX_USER", "1000:1000"),
            request_timeout_s=int(os.environ.get("TERRAAGENT_SANDBOX_TIMEOUT", "120")),
            sandbox_cpus=os.environ.get("TERRAAGENT_SANDBOX_CPUS", "1"),
            sandbox_memory=os.environ.get("TERRAAGENT_SANDBOX_MEMORY", "1g"),
            sandbox_pids_limit=os.environ.get("TERRAAGENT_SANDBOX_PIDS_LIMIT", "256"),
            enforce_current_chat_id_only=os.environ.get(
                "TERRAAGENT_ENFORCE_CURRENT_CHAT_ID_ONLY", "true"
            ).lower()
            not in {"0", "false", "no"},
            profile_max_chars=int(os.environ.get("TERRAAGENT_PROFILE_MAX_CHARS", "16000")),
        )


class DockerSandboxExecutor:
    """Start one ephemeral sandbox container for each TerraAgent runner request."""

    def __init__(self, config: TerraAgentSandboxServiceConfig):
        self.config = config

    async def run(self, payload: dict[str, Any]) -> Any:
        worker_payload, user_root, public_root = self._prepare_request(payload)
        if worker_payload.get("internal"):
            return await asyncio.to_thread(
                self._run_internal_blocking,
                worker_payload,
                user_root,
            )
        return await asyncio.to_thread(
            self._run_blocking,
            worker_payload,
            user_root,
            public_root,
        )

    async def stream_write_file(
        self,
        *,
        path: str,
        sender_id: str,
        chat_id: str,
        session_key: str,
        stream: Any,
        max_bytes: int,
    ) -> dict[str, Any]:
        """Stream a trusted upload into a session media file without JSON/base64 buffering."""
        worker_payload, user_root, _public_root = self._prepare_request(
            {
                "operation": "write_stream",
                "arguments": {"path": path},
                "internal": True,
                "sender_id": sender_id,
                "chat_id": chat_id,
                "session_key": session_key,
            }
        )
        layout = resolve_terraagent_paths(
            data_root=self.config.host_data_root,
            public_datasets_root=None,
            sender_id=str(worker_payload.get("sender_id") or ""),
            chat_id=str(worker_payload.get("chat_id") or ""),
            session_key=str(worker_payload.get("session_key") or ""),
            create=False,
        )
        sandbox_path = str(worker_payload["arguments"].get("path") or "").replace("\\", "/").strip()
        assert_internal_gateway_media_path(sandbox_path, layout, access="write")
        dest = self._resolve_internal_path(worker_payload["arguments"], user_root)
        return await self._stream_write_file(dest, stream=stream, max_bytes=max_bytes)

    async def _stream_write_file(
        self,
        dest: Path,
        *,
        stream: Any,
        max_bytes: int,
    ) -> dict[str, Any]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{dest.name}.",
            suffix=".tmp",
            dir=dest.parent,
        )
        tmp_path = Path(tmp_name)
        size = 0
        try:
            with os.fdopen(fd, "wb") as f:
                async for chunk in stream.iter_chunked(1024 * 1024):
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError("uploaded file is too large")
                    f.write(chunk)
                if size <= 0:
                    raise ValueError("uploaded file is empty")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, dest)
            os.chmod(dest, 0o644)
            try:
                uid, gid = (int(part) for part in self.config.bind_user.split(":", 1))
                os.chown(dest, uid, gid)
            except (OSError, ValueError):
                pass
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return {"size": size}

    def _prepare_request(self, payload: dict[str, Any]) -> tuple[dict[str, Any], Path, Path]:
        operation = str(payload.get("operation") or "")
        if not operation:
            raise TerraAgentPathError("operation is required")
        arguments = payload.get("arguments")
        if not isinstance(arguments, dict):
            raise TerraAgentPathError("arguments must be an object")
        sender_id = str(payload.get("sender_id") or "")
        chat_id = str(payload.get("chat_id") or "")
        session_key = str(payload.get("session_key") or f"websocket:{chat_id}")
        layout = resolve_terraagent_paths(
            data_root=self.config.host_data_root,
            public_datasets_root=None,
            sender_id=sender_id,
            chat_id=chat_id,
            session_key=session_key,
            create=False,
        )
        worker_payload = {
            "operation": operation,
            "arguments": arguments,
            "internal": bool(payload.get("internal")),
            "sender_id": layout.sender_id,
            "chat_id": layout.chat_id,
            "sender_component": layout.sender_component,
            "chat_component": layout.chat_component,
            "session_key": layout.session_key,
            "enforce_current_chat_id_only": self.config.enforce_current_chat_id_only,
        }
        exec_policy = payload.get("exec_policy")
        if isinstance(exec_policy, dict):
            worker_payload["exec_policy"] = exec_policy
        return worker_payload, layout.user_workspace_root, layout.public_datasets_root

    def _run_blocking(
        self,
        worker_payload: dict[str, Any],
        user_root: Path,
        public_root: Path,
    ) -> Any:
        self._ensure_session_layout(worker_payload, user_root, public_root)
        command = self._docker_base_args(user_root, public_root)
        command.extend(
            [
                "--user",
                self.config.bind_user,
                "--workdir",
                f"/workspace/sessions/{worker_payload['chat_component']}",
                self.config.sandbox_image,
                "python",
                "-m",
                "terraagent.sandbox.worker",
            ]
        )
        result = subprocess.run(
            command,
            input=json.dumps(worker_payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=self.config.request_timeout_s,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise TerraAgentSandboxError(detail or f"sandbox exited with code {result.returncode}")
        try:
            data = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise TerraAgentSandboxError(f"invalid sandbox response: {result.stdout!r}") from exc
        if not data.get("ok", True):
            raise TerraAgentSandboxError(str(data.get("error") or "sandbox worker failed"))
        return data.get("result")

    def _ensure_session_layout(
        self,
        worker_payload: dict[str, Any],
        user_root: Path,
        public_root: Path,
    ) -> None:
        chat_component = str(worker_payload["chat_component"])
        session_root = f"/workspace/sessions/{chat_component}"
        host_paths = [
            user_root / "sessions",
            user_root / "skills",
            user_root / "public" / "datasets",
            public_root,
            user_root / "sessions" / chat_component,
        ]
        for name in ("data", "assets", "work", "tool_results", "tmp", "history"):
            host_paths.append(user_root / "sessions" / chat_component / name)
        for path in host_paths:
            path.mkdir(parents=True, exist_ok=True)
        try:
            uid, gid = (int(part) for part in self.config.bind_user.split(":", 1))
            for path in host_paths:
                os.chown(path, uid, gid)
        except (OSError, ValueError):
            pass

        script = (
            "set -eu; "
            f"mkdir -p {session_root}/data {session_root}/assets {session_root}/work "
            f"{session_root}/tool_results {session_root}/history "
            f"{session_root}/tmp /workspace/skills"
        )
        command = self._docker_base_args(user_root, public_root)
        command.extend(["--user", self.config.bind_user, self.config.sandbox_image, "sh", "-c", script])
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=min(self.config.request_timeout_s, 60),
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise TerraAgentSandboxError(detail or "failed to initialize sandbox layout")

    def _run_internal_blocking(self, worker_payload: dict[str, Any], user_root: Path) -> Any:
        """Handle trusted internal state I/O without starting a sandbox container."""
        operation = str(worker_payload.get("operation") or "")
        arguments = worker_payload.get("arguments")
        if not isinstance(arguments, dict):
            raise TerraAgentPathError("arguments must be an object")
        layout = resolve_terraagent_paths(
            data_root=self.config.host_data_root,
            public_datasets_root=None,
            sender_id=str(worker_payload.get("sender_id") or ""),
            chat_id=str(worker_payload.get("chat_id") or ""),
            session_key=str(worker_payload.get("session_key") or ""),
            create=False,
        )
        if operation == "list_recent_session_targets":
            from terraagent.session.targets import list_recent_session_targets

            if set(arguments) != {"limit"}:
                raise TerraAgentPathError(
                    "list_recent_session_targets accepts only limit"
                )
            return list_recent_session_targets(
                self.config.host_data_root,
                limit=int(arguments.get("limit") or 0),
            )
        if operation in {
            "ensure_user_profile",
            "read_user_profile",
            "edit_user_profile",
        }:
            from terraagent.profile.storage import (
                edit_user_profile,
                ensure_user_profile,
                read_user_profile,
            )

            max_chars = self.config.profile_max_chars
            if operation == "ensure_user_profile":
                if arguments:
                    raise TerraAgentPathError("ensure_user_profile does not accept arguments")
                return ensure_user_profile(user_root, max_chars=max_chars)
            if operation == "read_user_profile":
                if set(arguments) != {"target"}:
                    raise TerraAgentPathError("read_user_profile accepts only target")
                return read_user_profile(
                    user_root,
                    str(arguments.get("target") or ""),
                    max_chars=max_chars,
                )
            if set(arguments) != {"target", "old_text", "new_text"}:
                raise TerraAgentPathError(
                    "edit_user_profile accepts only target, old_text, and new_text"
                )
            return edit_user_profile(
                user_root,
                str(arguments.get("target") or ""),
                old_text=arguments.get("old_text"),
                new_text=arguments.get("new_text"),
                max_chars=max_chars,
            )
        if operation == "snapshot_text_file":
            if set(arguments) != {"path", "max_bytes"}:
                raise TerraAgentPathError(
                    "snapshot_text_file accepts only path and max_bytes"
                )
            max_bytes = int(arguments.get("max_bytes") or 0)
            if max_bytes < 1 or max_bytes > 4 * 1024 * 1024:
                raise TerraAgentPathError("snapshot_text_file max_bytes is out of range")
            resolved = resolve_model_sandbox_path(
                str(arguments.get("path") or ""),
                layout,
                access="write",
                enforce_current_chat_id_only=self.config.enforce_current_chat_id_only,
            )
            return snapshot_text_file(
                resolved.host_path,
                sandbox_path=resolved.sandbox_path,
                max_bytes=max_bytes,
            )
        sandbox_path = str(arguments.get("path") or "").replace("\\", "/").strip()
        if operation in ("read_text",):
            assert_internal_read_text_path(sandbox_path, layout)
        elif operation in ("write_text_atomic",):
            assert_internal_write_text_path(sandbox_path, layout)
        elif operation in ("append_jsonl",):
            assert_internal_history_path(sandbox_path, layout)
        elif operation in ("delete_file",):
            try:
                assert_internal_write_text_path(sandbox_path, layout)
            except TerraAgentPathError:
                assert_internal_gateway_media_path(sandbox_path, layout, access="read")
        elif operation in ("read_bytes", "stat_file"):
            assert_internal_gateway_media_path(sandbox_path, layout, access="read")
        elif operation in ("write_bytes_atomic",):
            assert_internal_gateway_media_path(sandbox_path, layout, access="write")

        if operation == "read_text":
            if sandbox_path == "/workspace/public/skills" or sandbox_path.startswith(
                "/workspace/public/skills/"
            ):
                path = self._resolve_public_skills_path(sandbox_path, layout.public_skills_dir)
            else:
                path = self._resolve_internal_path(arguments, user_root)
            if not path.exists():
                return None
            if not path.is_file():
                raise TerraAgentPathError("internal path is not a file")
            return path.read_text(encoding="utf-8")
        if operation == "read_bytes":
            path = self._resolve_internal_path(arguments, user_root)
            if not path.exists():
                return None
            if not path.is_file():
                raise TerraAgentPathError("internal path is not a file")
            return base64.b64encode(path.read_bytes()).decode("ascii")
        if operation == "stat_file":
            path = self._resolve_internal_path(arguments, user_root)
            if not path.exists():
                return {"exists": False, "is_file": False, "size": None}
            if not path.is_file():
                return {"exists": True, "is_file": False, "size": None}
            return {"exists": True, "is_file": True, "size": path.stat().st_size}
        if operation == "write_text_atomic":
            path = self._resolve_internal_path(arguments, user_root)
            content = str(arguments.get("content") or "")
            fsync = bool(arguments.get("fsync"))
            atomic_write_text(path, content, fsync=fsync)
            return None
        if operation == "write_bytes_atomic":
            path = self._resolve_internal_path(arguments, user_root)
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
        if operation == "append_jsonl":
            path = self._resolve_internal_path(arguments, user_root)
            record = arguments.get("record")
            if not isinstance(record, dict):
                raise TerraAgentPathError("append_jsonl record must be an object")
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            return None
        if operation == "delete_file":
            path = self._resolve_internal_path(arguments, user_root)
            if not path.exists():
                return False
            if not path.is_file():
                raise TerraAgentPathError("internal path is not a file")
            path.unlink()
            return True
        if operation == "list_jsonl_files":
            path = self._resolve_internal_path(arguments, user_root, allow_dir=True)
            if not path.exists():
                return []
            if not path.is_dir():
                raise TerraAgentPathError("internal path is not a directory")
            prefix = user_root / "sessions"
            return [
                f"/workspace/sessions/{item.relative_to(prefix).as_posix()}"
                for item in sorted(path.glob("*.jsonl"))
                if item.is_file()
            ]
        if operation == "glob_files":
            pattern = str(arguments.get("pattern") or "").replace("\\", "/").strip()
            if not pattern.startswith("/workspace/sessions/"):
                raise TerraAgentPathError("glob_files pattern must be under /workspace/sessions/")
            rel_glob = pattern.removeprefix("/workspace/").lstrip("/")
            return [
                f"/workspace/{item.relative_to(user_root).as_posix()}"
                for item in sorted(user_root.glob(rel_glob))
                if item.is_file()
            ]
        if operation == "list_user_skill_names":
            skills_dir = user_root / "skills"
            if not skills_dir.exists():
                return []
            if not skills_dir.is_dir():
                raise TerraAgentPathError("skills path is not a directory")
            return sorted(item.name for item in skills_dir.iterdir() if item.is_dir())
        if operation == "list_public_skill_names":
            skills_dir = layout.public_skills_dir
            if not skills_dir.exists():
                return []
            if not skills_dir.is_dir():
                raise TerraAgentPathError("public skills path is not a directory")
            return sorted(item.name for item in skills_dir.iterdir() if item.is_dir())
        raise TerraAgentSandboxError(f"unsupported internal sandbox operation: {operation}")

    @staticmethod
    def _resolve_public_skills_path(sandbox_path: str, public_skills_root: Path) -> Path:
        """Map /workspace/public/skills/<rel> to the host public skills tree (read-only)."""
        rel = sandbox_path.replace("\\", "/").removeprefix("/workspace/public/skills").lstrip("/")
        root = public_skills_root.resolve(strict=False)
        path = (root / rel).resolve(strict=False) if rel else root
        path.relative_to(root)
        return path

    @staticmethod
    def _resolve_internal_path(
        arguments: dict[str, Any],
        user_root: Path,
        *,
        allow_dir: bool = False,
    ) -> Path:
        sandbox_path = str(arguments.get("path") or "").replace("\\", "/").strip()
        if not sandbox_path.startswith("/workspace/") and sandbox_path != "/workspace":
            raise TerraAgentPathError("internal path must be inside /workspace")
        if sandbox_path == "/workspace/skills" or sandbox_path.startswith("/workspace/skills/"):
            rel = sandbox_path.removeprefix("/workspace/").lstrip("/")
            path = (user_root / rel).resolve(strict=False)
            path.relative_to(user_root.resolve(strict=False))
            return path
        if not (
            sandbox_path == "/workspace/sessions"
            or sandbox_path.startswith("/workspace/sessions/")
        ):
            raise TerraAgentPathError("internal TerraAgent I/O is limited to /workspace/sessions")
        rel = sandbox_path.removeprefix("/workspace/").lstrip("/")
        path = (user_root / rel).resolve(strict=False)
        sessions_root = (user_root / "sessions").resolve(strict=False)
        if allow_dir and path == sessions_root:
            return path
        path.relative_to(sessions_root)
        return path

    def _docker_base_args(self, user_root: Path, public_root: Path) -> list[str]:
        return [
            self.config.docker_binary,
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=128m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            self.config.sandbox_pids_limit,
            "--memory",
            self.config.sandbox_memory,
            "--cpus",
            self.config.sandbox_cpus,
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "-v",
            f"{user_root}:/workspace",
            # Mount the whole shared public tree read-only so both public/datasets
            # and public/skills are visible inside the sandbox.
            "-v",
            f"{public_root.parent}:/workspace/public:ro",
        ]


def create_app(config: TerraAgentSandboxServiceConfig | None = None) -> web.Application:
    executor = DockerSandboxExecutor(config or TerraAgentSandboxServiceConfig.from_env())
    app = web.Application(client_max_size=0)
    app[_EXECUTOR_KEY] = executor

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def run(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise TerraAgentPathError("request payload must be an object")
            result = await request.app[_EXECUTOR_KEY].run(payload)
            return web.json_response({"ok": True, "result": result})
        except (TerraAgentSandboxError, TerraAgentPathError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def write_file(request: web.Request) -> web.Response:
        try:
            max_bytes = int(request.query.get("max_bytes") or "0")
            if max_bytes <= 0:
                raise TerraAgentPathError("max_bytes must be positive")
            result = await request.app[_EXECUTOR_KEY].stream_write_file(
                path=str(request.query.get("path") or ""),
                sender_id=str(request.query.get("sender_id") or ""),
                chat_id=str(request.query.get("chat_id") or ""),
                session_key=str(request.query.get("session_key") or ""),
                stream=request.content,
                max_bytes=max_bytes,
            )
            return web.json_response({"ok": True, "result": result})
        except (TerraAgentSandboxError, TerraAgentPathError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    app.router.add_get("/health", health)
    app.router.add_post("/v1/run", run)
    app.router.add_post("/v1/files/write", write_file)
    return app


def main() -> None:
    port = int(os.environ.get("TERRAAGENT_SANDBOX_RUNNER_PORT", "8787"))
    web.run_app(create_app(), host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
