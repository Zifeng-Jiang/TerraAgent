import json
import os
from pathlib import Path

import pytest

from terraagent.config.schema import RuntimeConfig, TerraAgentConfig
from terraagent.runtime.context import TerraAgentRunContext
from terraagent.runtime.user_workspace import _SESSION_SUBDIRS, resolve_terraagent_paths
from terraagent.sandbox.client import TerraAgentSandboxClient, _LocalSandboxBackend
from terraagent.sandbox.python import guard_python_source, run_sandbox_python


def _config(tmp_path: Path) -> RuntimeConfig:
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


def test_session_subdirs_exclude_output() -> None:
    assert "output" not in _SESSION_SUBDIRS


def test_layout_does_not_create_output_dir(tmp_path: Path) -> None:
    layout = resolve_terraagent_paths(
        data_root=Path(_config(tmp_path).data_root),
        public_datasets_root=None,
        sender_id="abc123",
        chat_id="chat-1",
        create=True,
    )
    assert layout.session_root.is_dir()
    assert not (layout.session_root / "output").exists()


def test_guard_blocks_subprocess_import() -> None:
    assert guard_python_source("import subprocess\nsubprocess.run(['echo'])") is not None


def test_guard_allows_os_path_and_shutil() -> None:
    source = (
        "import os\n"
        "import shutil\n"
        "from pathlib import Path\n"
        "Path('assets/out.txt').write_text('ok', encoding='utf-8')\n"
        "shutil.copy('assets/out.txt', 'work/copy.txt')\n"
        "os.path.join('assets', 'a.tif')\n"
    )
    assert guard_python_source(source) is None


def test_guard_blocks_os_system() -> None:
    assert guard_python_source("import os\nos.system('echo hi')") is not None


def test_guard_blocks_os_environ_subscript() -> None:
    assert guard_python_source("import os\nx = os.environ['HOME']") is not None
    assert guard_python_source("import os\nos.environ['SECRET'] = 'x'") is not None


@pytest.mark.asyncio
async def test_exec_python_blocks_subprocess_without_spawn(tmp_path: Path, monkeypatch) -> None:
    ctx = _ctx(tmp_path)
    spawned = False

    async def fake_spawn(*_args, **_kwargs):
        nonlocal spawned
        spawned = True
        raise AssertionError("should not spawn")

    monkeypatch.setattr("terraagent.sandbox.python._spawn_python", fake_spawn)
    result = await _LocalSandboxBackend._exec_python(
        {"code": "import subprocess"},
        ctx,
    )
    assert not spawned
    payload = json.loads(result)
    assert payload["exit_code"] == -1
    assert payload["generated_files"] == []


@pytest.mark.asyncio
async def test_exec_python_print_ok_json(tmp_path: Path, monkeypatch) -> None:
    ctx = _ctx(tmp_path)

    class _Proc:
        returncode = 0

        async def communicate(self):
            return (b"ok\n", b"")

    async def fake_spawn(*_args, **_kwargs):
        return _Proc()

    monkeypatch.setattr("terraagent.sandbox.python._spawn_python", fake_spawn)
    result = await _LocalSandboxBackend._exec_python({"code": "print('ok')"}, ctx)
    payload = json.loads(result)
    assert payload["exit_code"] == 0
    assert payload["timed_out"] is False
    assert "ok" in payload["output"]


@pytest.mark.asyncio
async def test_generated_files_includes_assets_and_work(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    assets_file = ctx.layout.session_root / "assets" / "plot.png"
    work_file = ctx.layout.session_root / "work" / "cache.tif"
    assets_file.parent.mkdir(parents=True, exist_ok=True)
    work_file.parent.mkdir(parents=True, exist_ok=True)
    assets_file.write_bytes(b"png")
    code = (
        "from pathlib import Path\n"
        "Path('work/cache.tif').write_bytes(b'tif')\n"
        "Path('assets/plot.png').write_bytes(b'png2')\n"
    )
    result = await run_sandbox_python(layout=ctx.layout, code=code, timeout=30)
    payload = json.loads(result)
    paths = set(payload["generated_files"])
    assert f"{ctx.layout.sandbox_session_root}/work/cache.tif" in paths
    assert f"{ctx.layout.sandbox_session_root}/assets/plot.png" in paths


@pytest.mark.asyncio
async def test_generated_files_excludes_logs(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    history = ctx.layout.session_root / "logs" / "history.jsonl"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text('{"role":"user"}\n', encoding="utf-8")
    result = await run_sandbox_python(
        layout=ctx.layout,
        code=(
            "from pathlib import Path\n"
            "p = Path('logs/history.jsonl')\n"
            "p.write_text(p.read_text() + '{\"x\":1}\\n', encoding='utf-8')\n"
        ),
        timeout=30,
    )
    payload = json.loads(result)
    assert not any("/logs/" in path for path in payload["generated_files"])


@pytest.mark.asyncio
async def test_exec_python_env_minimal(tmp_path: Path, monkeypatch) -> None:
    secret_name = "TERRAAGENT_EXEC_PYTHON_TEST_SECRET"
    secret_value = "must-not-leak"
    os.environ[secret_name] = secret_value
    captured_env: dict[str, str] = {}
    ctx = _ctx(tmp_path)

    class _Proc:
        returncode = 0

        async def communicate(self):
            return (b"", b"")

    async def fake_spawn(_cmd, _cwd, env):
        captured_env.update(env)
        return _Proc()

    try:
        monkeypatch.setattr("terraagent.sandbox.python._spawn_python", fake_spawn)
        await _LocalSandboxBackend._exec_python({"code": "print(1)"}, ctx)
        assert secret_name not in captured_env
        assert captured_env["HOME"] == "/workspace"
    finally:
        os.environ.pop(secret_name, None)


@pytest.mark.asyncio
async def test_exec_python_rejects_other_chat_script(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    other = _ctx(tmp_path, chat_id="chat-2")
    script = other.layout.session_root / "work" / "run.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("print('hi')", encoding="utf-8")
    sandbox_script = "/workspace/sessions/chat-2/work/run.py"
    result = await _LocalSandboxBackend._exec_python({"script_path": sandbox_script}, ctx)
    payload = json.loads(result)
    assert payload["exit_code"] == -1
    assert "Error:" in payload["output"]


def test_runner_payload_includes_exec_policy_for_exec_python(tmp_path: Path) -> None:
    config = TerraAgentConfig()
    config.tools.exec.allowed_env_keys = ["MY_TOOL_KEY"]
    terra = _config(tmp_path)
    ctx = _ctx(tmp_path)
    client = TerraAgentSandboxClient(terra, tools_config=config)
    payload = client._payload("exec_python", {"code": "print(1)"}, ctx, internal=False)
    assert payload["exec_policy"]["allowed_env_keys"] == ["MY_TOOL_KEY"]
