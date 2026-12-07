"""TerraAgent sandbox Python execution with AST guards and JSON results."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sys
from contextlib import suppress
from pathlib import Path

from terraagent.runtime.user_workspace import (
    TerraAgentPathError,
    TerraAgentPathLayout,
    resolve_model_sandbox_path,
)
from terraagent.sandbox.shell import (
    SandboxExecPolicy,
    build_sandbox_exec_env,
)
from terraagent.utils.helpers import truncate_text

_MAX_TIMEOUT = 600
_MAX_OUTPUT = 10_000

_EXCLUDED_DIR_PREFIXES = ("logs/", "tool_results/", "__pycache__/")
_EXCLUDED_FILE_SUFFIXES = (".pyc", ".pyo")

# Network/process escape imports stay blocked; stdlib path/file helpers (os, shutil) are allowed
# inside the isolated Docker sandbox. Dangerous os APIs are blocked by attribute call checks below.
_DENIED_IMPORT_ROOTS = frozenset({
    "subprocess",
    "socket",
    "urllib",
    "http",
    "requests",
    "ftplib",
    "telnetlib",
    "ctypes",
    "pty",
    "fcntl",
})

_DENIED_CALL_NAMES = frozenset({
    "eval",
    "exec",
    "compile",
    "__import__",
    "input",
})

_DENIED_OS_CALL_ATTRS = frozenset({
    "system",
    "execl",
    "execle",
    "execlp",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "popen",
    "posix_spawn",
    "fork",
    "forkpty",
    "kill",
    "killpg",
})


def _should_skip_session_rel_path(rel_posix: str) -> bool:
    normalized = rel_posix.replace("\\", "/").lstrip("./")
    if not normalized:
        return True
    for prefix in _EXCLUDED_DIR_PREFIXES:
        if normalized == prefix.rstrip("/") or normalized.startswith(prefix):
            return True
    return normalized.endswith(_EXCLUDED_FILE_SUFFIXES)


def snapshot_session_files(session_root: Path) -> dict[str, tuple[int, int]]:
    """Capture mtime_ns and size for files under the session root."""
    snapshot: dict[str, tuple[int, int]] = {}
    if not session_root.is_dir():
        return snapshot
    for path in session_root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(session_root).as_posix()
        if _should_skip_session_rel_path(rel):
            continue
        stat = path.stat()
        snapshot[rel] = (stat.st_mtime_ns, stat.st_size)
    return snapshot


def host_relative_to_sandbox_path(layout: TerraAgentPathLayout, rel_posix: str) -> str:
    rel = rel_posix.replace("\\", "/").lstrip("/")
    return f"{layout.sandbox_session_root}/{rel}"


def diff_session_snapshots(
    before: dict[str, tuple[int, int]],
    after: dict[str, tuple[int, int]],
    layout: TerraAgentPathLayout,
) -> list[str]:
    """Return sandbox paths for files added or changed since the before snapshot."""
    changed: list[str] = []
    for rel, meta in sorted(after.items()):
        if before.get(rel) != meta:
            changed.append(host_relative_to_sandbox_path(layout, rel))
    return changed


def _is_os_environ_access(node: ast.AST) -> bool:
    """True when the AST node refers to os.environ (attribute or subscript base)."""
    return isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and (
        node.value.id == "os" and node.attr == "environ"
    )


def guard_python_source(source: str) -> str | None:
    """Best-effort AST guard for TerraAgent sandbox Python execution."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return f"Error: invalid Python syntax ({exc.msg} at line {exc.lineno})"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _DENIED_IMPORT_ROOTS:
                    return f"Error: import of '{alias.name}' is blocked in TerraAgent sandbox Python"
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                root = node.module.split(".", 1)[0]
                if root in _DENIED_IMPORT_ROOTS:
                    return f"Error: import from '{node.module}' is blocked in TerraAgent sandbox Python"
        elif isinstance(node, ast.Attribute):
            if _is_os_environ_access(node):
                return "Error: access to os.environ is blocked in TerraAgent sandbox Python"
        elif isinstance(node, ast.Subscript):
            if _is_os_environ_access(node.value):
                return "Error: access to os.environ is blocked in TerraAgent sandbox Python"
        elif isinstance(node, ast.Call):
            func = node.func
            name: str | None = None
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
                if (
                    isinstance(func.value, ast.Name)
                    and func.value.id == "os"
                    and name in _DENIED_OS_CALL_ATTRS
                ):
                    return f"Error: call to os.{name} is blocked in TerraAgent sandbox Python"
            if name in _DENIED_CALL_NAMES:
                return f"Error: call to '{name}' is blocked in TerraAgent sandbox Python"
            if name == "open" and node.args:
                path_arg = node.args[0]
                if isinstance(path_arg, ast.Constant) and isinstance(path_arg.value, str):
                    path_value = path_arg.value.replace("\\", "/")
                    if path_value.startswith("/") or ".." in path_value:
                        return (
                            "Error: open() with absolute or parent-relative paths is blocked "
                            "in TerraAgent sandbox Python"
                        )
                    if path_value == "history" or path_value.startswith("history/"):
                        return (
                            "Error: open() on history/ session state paths is blocked "
                            "in TerraAgent sandbox Python"
                        )
    return None


def serialize_python_result(
    *,
    output: str,
    generated_files: list[str],
    exit_code: int,
    timed_out: bool,
) -> str:
    body = truncate_text(output, _MAX_OUTPUT)
    if generated_files:
        summary = "Generated files: " + ", ".join(generated_files)
        body = f"{body}\n{summary}" if body else summary
    return json.dumps(
        {
            "output": body,
            "generated_files": generated_files,
            "exit_code": exit_code,
            "timed_out": timed_out,
        },
        ensure_ascii=False,
    )


async def run_sandbox_python(
    *,
    layout: TerraAgentPathLayout,
    code: str | None = None,
    script_path: str | None = None,
    timeout: int = 60,
    policy: SandboxExecPolicy | None = None,
    enforce_current_chat_id_only: bool = True,
) -> str:
    """Execute Python in the TerraAgent sandbox session and return a JSON string."""
    exec_policy = policy or SandboxExecPolicy()
    source = str(code or "").strip()
    cmd: list[str] | None = None

    if code is not None and source:
        guard_error = guard_python_source(source)
        if guard_error:
            return serialize_python_result(
                output=guard_error,
                generated_files=[],
                exit_code=-1,
                timed_out=False,
            )
        cmd = [sys.executable, "-c", source]
    elif script_path:
        try:
            resolved = resolve_model_sandbox_path(
                str(script_path),
                layout,
                access="read",
                enforce_current_chat_id_only=enforce_current_chat_id_only,
            )
        except TerraAgentPathError as exc:
            return serialize_python_result(
                output=f"Error: {exc}",
                generated_files=[],
                exit_code=-1,
                timed_out=False,
            )
        script_text = resolved.host_path.read_text(encoding="utf-8")
        guard_error = guard_python_source(script_text)
        if guard_error:
            return serialize_python_result(
                output=guard_error,
                generated_files=[],
                exit_code=-1,
                timed_out=False,
            )
        cmd = [sys.executable, str(resolved.host_path)]
    else:
        return serialize_python_result(
            output="Error: provide code or script_path",
            generated_files=[],
            exit_code=-1,
            timed_out=False,
        )

    before = snapshot_session_files(layout.session_root)
    effective_timeout = max(1, min(int(timeout or 60), _MAX_TIMEOUT))
    env = build_sandbox_exec_env(layout, allowed_env_keys=exec_policy.allowed_env_keys)
    cwd = str(layout.session_root)

    try:
        process = await _spawn_python(cmd, cwd, env)
        timed_out = False
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError:
            timed_out = True
            await _kill_process(process)
            stdout, stderr = b"", b""

        output_parts: list[str] = []
        if stdout:
            output_parts.append(stdout.decode("utf-8", errors="replace"))
        if stderr:
            stderr_text = stderr.decode("utf-8", errors="replace")
            if stderr_text.strip():
                output_parts.append(f"STDERR:\n{stderr_text}")
        if timed_out:
            output_parts.append(f"Error: Python execution timed out after {effective_timeout} seconds")

        after = snapshot_session_files(layout.session_root)
        generated_files = diff_session_snapshots(before, after, layout)
        exit_code = -1 if timed_out else int(process.returncode or 0)
        return serialize_python_result(
            output="\n".join(output_parts) if output_parts else "(no output)",
            generated_files=generated_files,
            exit_code=exit_code,
            timed_out=timed_out,
        )
    except Exception as exc:
        return serialize_python_result(
            output=f"Error executing Python: {exc}",
            generated_files=[],
            exit_code=-1,
            timed_out=False,
        )


async def _spawn_python(
    cmd: list[str],
    cwd: str,
    env: dict[str, str],
) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        *cmd,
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
