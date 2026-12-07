import os
from pathlib import Path

import pytest

from terraagent.config.schema import RuntimeConfig, TerraAgentConfig
from terraagent.runtime.context import TerraAgentRunContext
from terraagent.sandbox.client import TerraAgentSandboxClient, _LocalSandboxBackend
from terraagent.sandbox.shell import (
    SandboxExecPolicy,
    build_sandbox_exec_env,
    guard_sandbox_shell_command,
    run_sandbox_shell,
)


def _config(tmp_path: Path):
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )


def _ctx(tmp_path: Path, chat_id: str = "chat-1") -> TerraAgentRunContext:
    config = _config(tmp_path)
    return TerraAgentRunContext.from_config(
        config,
        sender_id="abc123",
        chat_id=chat_id,
        session_key=f"websocket:{chat_id}",
    )


@pytest.mark.asyncio
async def test_exec_shell_blocks_rm_rf(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = await _LocalSandboxBackend._exec_shell(
        {"command": "rm -rf /workspace/sessions/chat-1"},
        ctx,
    )
    assert "blocked by deny pattern" in result


@pytest.mark.asyncio
async def test_exec_shell_blocks_internal_url(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = await _LocalSandboxBackend._exec_shell(
        {"command": "curl http://127.0.0.1/secret"},
        ctx,
    )
    assert "internal/private URL" in result


@pytest.mark.asyncio
async def test_exec_shell_rejects_other_chat_working_dir(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    result = await _LocalSandboxBackend._exec_shell(
        {
            "command": "echo hello",
            "working_dir": "/workspace/sessions/other-chat",
        },
        ctx,
    )
    assert "Error:" in result
    assert "outside" in result.lower() or "Phase 1" in result or "chat_id" in result


@pytest.mark.asyncio
async def test_exec_shell_echo_success(tmp_path: Path, monkeypatch) -> None:
    ctx = _ctx(tmp_path)

    async def fake_spawn(command: str, cwd: str, env: dict[str, str]):
        class _Proc:
            returncode = 0

            async def communicate(self):
                return (b"hello\n", b"")

        return _Proc()

    monkeypatch.setattr("terraagent.sandbox.shell._spawn_bash", fake_spawn)
    result = await _LocalSandboxBackend._exec_shell({"command": "echo hello"}, ctx)
    assert "hello" in result
    assert "Exit code: 0" in result


@pytest.mark.asyncio
async def test_exec_shell_env_is_minimal_and_home_is_workspace(tmp_path: Path, monkeypatch) -> None:
    secret_name = "TERRAAGENT_EXEC_SHELL_TEST_SECRET"
    secret_value = "must-not-leak"
    os.environ[secret_name] = secret_value
    captured_env: dict[str, str] = {}

    async def fake_spawn(command: str, cwd: str, env: dict[str, str]):
        captured_env.update(env)

        class _Proc:
            returncode = 0

            async def communicate(self):
                return (b"ok\n", b"")

        return _Proc()

    try:
        ctx = _ctx(tmp_path)
        monkeypatch.setattr("terraagent.sandbox.shell._spawn_bash", fake_spawn)
        result = await _LocalSandboxBackend._exec_shell({"command": "echo ok"}, ctx)
        assert result.endswith("Exit code: 0")
        assert secret_name not in captured_env
        assert captured_env["HOME"] == "/workspace"
    finally:
        os.environ.pop(secret_name, None)


def test_build_sandbox_exec_env_uses_workspace_home(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    env = build_sandbox_exec_env(ctx.layout)
    assert env["HOME"] == "/workspace"
    assert env["PYTHONUNBUFFERED"] == "1"
    assert "TERM" in env


def test_guard_blocks_path_traversal(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    error = guard_sandbox_shell_command("cat ../other/file", ctx.layout.session_root)
    assert error is not None
    assert "path traversal" in error


def test_guard_allows_public_datasets_read(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    public_root = ctx.layout.public_datasets_root
    error = guard_sandbox_shell_command(
        f"cat {public_root}/foo.tif",
        ctx.layout.session_root,
        allowed_absolute_roots=[public_root],
    )
    assert error is None


def test_guard_blocks_public_without_allow(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    public_root = ctx.layout.public_datasets_root
    error = guard_sandbox_shell_command(
        f"cat {public_root}/foo.tif",
        ctx.layout.session_root,
    )
    assert error is not None
    assert "path outside working dir" in error


@pytest.mark.asyncio
async def test_exec_shell_allows_public_dataset_path(tmp_path: Path, monkeypatch) -> None:
    ctx = _ctx(tmp_path)

    async def fake_spawn(command: str, cwd: str, env: dict[str, str]):
        class _Proc:
            returncode = 0

            async def communicate(self):
                return (b"public-bytes\n", b"")

        return _Proc()

    monkeypatch.setattr("terraagent.sandbox.shell._spawn_bash", fake_spawn)
    result = await _LocalSandboxBackend._exec_shell(
        {"command": f"cat {ctx.layout.public_datasets_root}/foo.tif"},
        ctx,
    )
    assert "path outside working dir" not in result
    assert "Exit code: 0" in result


def test_runner_payload_includes_exec_policy_from_tools_config(tmp_path: Path) -> None:
    config = TerraAgentConfig()
    config.tools.exec.deny_patterns = [r"custom_deny_token"]
    terra = _config(tmp_path)
    ctx = _ctx(tmp_path)
    client = TerraAgentSandboxClient(terra, tools_config=config)
    payload = client._payload("exec_shell", {"command": "echo hi"}, ctx, internal=False)
    assert payload["exec_policy"]["deny_patterns"] == [r"custom_deny_token"]


@pytest.mark.asyncio
async def test_run_sandbox_shell_uses_bash_not_shell_meta(tmp_path: Path, monkeypatch) -> None:
    ctx = _ctx(tmp_path)
    calls: list[list[str]] = []

    async def fake_spawn(command: str, cwd: str, env: dict[str, str]):
        calls.append([command, cwd, env["HOME"]])

        class _Proc:
            returncode = 0

            async def communicate(self):
                return (b"ok\n", b"")

        return _Proc()

    monkeypatch.setattr(
        "terraagent.sandbox.shell._spawn_bash",
        fake_spawn,
    )
    await run_sandbox_shell("echo ok", ctx.layout, policy=SandboxExecPolicy())
    assert calls
    assert calls[0][0] == "echo ok"
    assert calls[0][1] == str(ctx.layout.session_root)
    assert calls[0][2] == "/workspace"
