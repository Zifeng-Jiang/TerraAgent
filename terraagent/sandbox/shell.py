"""TerraAgent sandbox shell execution with hardened env and command guards."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from terraagent.runtime.user_workspace import (
    TerraAgentPathError,
    TerraAgentPathLayout,
    resolve_model_sandbox_path,
)
from terraagent.security.network import contains_internal_url
from terraagent.utils.helpers import truncate_text

_MAX_TIMEOUT = 600
_MAX_OUTPUT = 10_000

_WORKSPACE_BOUNDARY_NOTE = (
    "\n\nNote: this is a hard policy boundary, not a transient failure. "
    "Do NOT retry with shell tricks (symlinks, base64 piping, alternative "
    "tools, working_dir overrides). If the user genuinely needs this "
    "resource, tell them you cannot reach it under the current "
    "TerraAgent session boundary and ask how to proceed."
)

# Copied from terraagent ExecTool defaults; keep in sync intentionally for Phase 1 parity.
_DEFAULT_DENY_PATTERNS: tuple[str, ...] = (
    r"\brm\s+-[rf]{1,2}\b",
    r"\bdel\s+/[fq]\b",
    r"\brmdir\s+/s\b",
    r"(?:^|[;&|]\s*)format(?!=)\b",
    r"\b(mkfs|diskpart)\b",
    r"\bdd\s+if=",
    r">\s*/dev/sd",
    r"\b(shutdown|reboot|poweroff)\b",
    r":\(\)\s*\{.*\};\s*:",
    r">>?\s*\S*(?:history/|history\.jsonl|\.cursor)",
    r"\btee\b[^|;&<>]*(?:history/|history\.jsonl|\.cursor)",
    r"\b(?:cp|mv)\b(?:\s+[^\s|;&<>]+)+\s+\S*(?:history/|history\.jsonl|\.cursor)",
    r"\bdd\b[^|;&<>]*\bof=\S*(?:history/|history\.jsonl|\.cursor)",
    r"\bsed\s+-i[^|;&<>]*(?:history/|history\.jsonl|\.cursor)",
    # TerraAgent legacy top-level session JSONL.
    r">>?\s*\S*websocket_[^/\s]+\.jsonl",
    r"\btee\b[^|;&<>]*websocket_[^/\s]+\.jsonl",
    r"\b(?:cp|mv)\b(?:\s+[^\s|;&<>]+)+\s+\S*websocket_[^/\s]+\.jsonl",
    r"\bdd\b[^|;&<>]*\bof=\S*websocket_[^/\s]+\.jsonl",
    r"\bsed\s+-i[^|;&<>]*websocket_[^/\s]+\.jsonl",
)

_BENIGN_DEVICE_PATHS: frozenset[str] = frozenset({
    "/dev/null",
    "/dev/zero",
    "/dev/full",
    "/dev/random",
    "/dev/urandom",
    "/dev/stdin",
    "/dev/stdout",
    "/dev/stderr",
    "/dev/tty",
})


@dataclass(slots=True)
class SandboxExecPolicy:
    """Optional overrides for TerraAgent sandbox shell execution."""

    deny_patterns: list[str] = field(default_factory=list)
    allow_patterns: list[str] = field(default_factory=list)
    allowed_env_keys: list[str] = field(default_factory=list)

    def merged_deny_patterns(self) -> list[str]:
        return [*self.deny_patterns, *_DEFAULT_DENY_PATTERNS]

    def to_payload(self) -> dict[str, list[str]]:
        return {
            "deny_patterns": list(self.deny_patterns),
            "allow_patterns": list(self.allow_patterns),
            "allowed_env_keys": list(self.allowed_env_keys),
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any] | None) -> "SandboxExecPolicy":
        if not payload:
            return cls()
        return cls(
            deny_patterns=[str(item) for item in payload.get("deny_patterns") or []],
            allow_patterns=[str(item) for item in payload.get("allow_patterns") or []],
            allowed_env_keys=[str(item) for item in payload.get("allowed_env_keys") or []],
        )


def exec_policy_from_config(config: Any) -> SandboxExecPolicy:
    """Build exec policy from terraagent ToolsConfig.exec when available."""
    tools = getattr(config, "tools", None)
    exec_cfg = getattr(tools, "exec", None) if tools is not None else getattr(config, "exec", None)
    if exec_cfg is None:
        return SandboxExecPolicy()
    return SandboxExecPolicy(
        deny_patterns=list(getattr(exec_cfg, "deny_patterns", []) or []),
        allow_patterns=list(getattr(exec_cfg, "allow_patterns", []) or []),
        allowed_env_keys=list(getattr(exec_cfg, "allowed_env_keys", []) or []),
    )


def build_sandbox_exec_env(
    layout: TerraAgentPathLayout,
    *,
    allowed_env_keys: list[str] | None = None,
) -> dict[str, str]:
    """Build a minimal subprocess environment for TerraAgent sandbox subprocesses.

    Used by exec_shell and exec_python. HOME is the user bind root (/workspace/).
    cwd is set separately to session_root.
    """
    home = layout.sandbox_user_workspace.rstrip("/") or "/workspace"
    env = {
        "HOME": home,
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "PYTHONUNBUFFERED": "1",
    }
    for key in allowed_env_keys or []:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    return env


def resolve_shell_working_dir(
    working_dir: str | None,
    layout: TerraAgentPathLayout,
    *,
    enforce_current_chat_id_only: bool = True,
) -> Path:
    """Resolve working_dir to the current session root on the host."""
    resolved = resolve_model_sandbox_path(
        working_dir or ".",
        layout,
        access="read",
        enforce_current_chat_id_only=enforce_current_chat_id_only,
    )
    return resolved.host_path


def guard_sandbox_shell_command(
    command: str,
    cwd_host_path: Path,
    *,
    policy: SandboxExecPolicy | None = None,
    allowed_absolute_roots: list[Path] | None = None,
) -> str | None:
    """Best-effort safety guard aligned with terraagent ExecTool for TerraAgent."""
    exec_policy = policy or SandboxExecPolicy()
    cmd = command.strip()
    lower = cmd.lower()

    explicitly_allowed = bool(exec_policy.allow_patterns) and any(
        re.search(pattern, lower) for pattern in exec_policy.allow_patterns
    )
    if not explicitly_allowed:
        for pattern in exec_policy.merged_deny_patterns():
            if re.search(pattern, lower):
                return "Error: Command blocked by deny pattern filter"

        if exec_policy.allow_patterns:
            return "Error: Command blocked by allowlist filter (not in allowlist)"

    if contains_internal_url(cmd):
        return "Error: Command blocked by safety guard (internal/private URL detected)"

    if "..\\" in cmd or "../" in cmd:
        return (
            "Error: Command blocked by safety guard (path traversal detected)"
            + _WORKSPACE_BOUNDARY_NOTE
        )

    cwd_path = cwd_host_path.resolve()
    for raw in _extract_absolute_paths(cmd):
        try:
            expanded = os.path.expandvars(raw.strip())
            if _is_benign_device_path(expanded):
                continue
            path = Path(expanded).expanduser().resolve()
        except Exception:
            continue

        if _is_benign_device_path(str(path)):
            continue

        if path.is_absolute() and cwd_path not in path.parents and path != cwd_path:
            if allowed_absolute_roots and any(
                root.resolve() in path.parents or path == root.resolve()
                for root in allowed_absolute_roots
            ):
                continue
            return (
                "Error: Command blocked by safety guard (path outside working dir)"
                + _WORKSPACE_BOUNDARY_NOTE
            )

    return None


async def run_sandbox_shell(
    command: str,
    layout: TerraAgentPathLayout,
    *,
    timeout: int = 60,
    working_dir: str | None = None,
    policy: SandboxExecPolicy | None = None,
    enforce_current_chat_id_only: bool = True,
) -> str:
    """Execute a shell command inside the TerraAgent sandbox session."""
    if not command.strip():
        return "Error: command is required"

    try:
        cwd_host = resolve_shell_working_dir(
            working_dir,
            layout,
            enforce_current_chat_id_only=enforce_current_chat_id_only,
        )
    except TerraAgentPathError as exc:
        return f"Error: {exc}"

    guard_error = guard_sandbox_shell_command(
        command,
        cwd_host,
        policy=policy,
        allowed_absolute_roots=[layout.user_skills_dir, layout.public_datasets_root],
    )
    if guard_error:
        return guard_error

    exec_policy = policy or SandboxExecPolicy()
    effective_timeout = max(1, min(int(timeout or 60), _MAX_TIMEOUT))
    env = build_sandbox_exec_env(layout, allowed_env_keys=exec_policy.allowed_env_keys)

    try:
        process = await _spawn_bash(command, str(cwd_host), env)
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError:
            await _kill_process(process)
            return f"Error: Command timed out after {effective_timeout} seconds"
        except asyncio.CancelledError:
            await _kill_process(process)
            raise

        output_parts: list[str] = []
        if stdout:
            output_parts.append(stdout.decode("utf-8", errors="replace"))
        if stderr:
            stderr_text = stderr.decode("utf-8", errors="replace")
            if stderr_text.strip():
                output_parts.append(f"STDERR:\n{stderr_text}")
        output_parts.append(f"\nExit code: {process.returncode}")
        result = "\n".join(output_parts) if output_parts else "(no output)"
        return truncate_text(result, _MAX_OUTPUT)
    except Exception as exc:
        return f"Error executing command: {exc}"


async def _spawn_bash(command: str, cwd: str, env: dict[str, str]) -> asyncio.subprocess.Process:
    bash = shutil.which("bash") or "/bin/bash"
    return await asyncio.create_subprocess_exec(
        bash,
        "-l",
        "-c",
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
    )


async def _kill_process(process: asyncio.subprocess.Process) -> None:
    process.kill()
    try:
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=5.0)
    finally:
        try:
            os.waitpid(process.pid, os.WNOHANG)
        except (ProcessLookupError, ChildProcessError):
            pass


def _is_benign_device_path(path: str) -> bool:
    if path in _BENIGN_DEVICE_PATHS:
        return True
    return path.startswith("/dev/fd/")


def _extract_absolute_paths(command: str) -> list[str]:
    win_paths = re.findall(
        r"(?:[A-Za-z]:[^\s\"'|><;]*|\\\\[^\s\"'|><;]+(?:\\[^\s\"'|><;]+)*)",
        command,
    )
    posix_paths = re.findall(r"(?:^|[\s|>'\"])(/[^\s\"'>;|<]+)", command)
    home_paths = re.findall(r"(?:^|[\s>'\"])(~[^\s\"'>;|<]*)", command)
    return win_paths + posix_paths + home_paths
