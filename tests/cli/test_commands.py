"""CLI contract tests for the standalone TerraAgent runtime."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

from terraagent.bus.events import OutboundMessage
from terraagent.cli.commands import app
from terraagent.config.schema import TerraAgentConfig

runner = CliRunner()


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


@pytest.fixture
def mock_config_path(tmp_path: Path):
    """Isolate onboard from the real ~/.terraagent configuration."""
    with (
        patch("terraagent.config.loader.get_config_path") as get_config_path,
        patch("terraagent.config.loader.save_config") as save_config,
        patch("terraagent.config.loader.load_config") as load_config,
        patch("terraagent.channels.registry.discover_all", return_value={}),
    ):
        config_file = tmp_path / ".terraagent" / "config.json"
        get_config_path.return_value = config_file
        load_config.side_effect = lambda _path=None: TerraAgentConfig()

        def _save(config: TerraAgentConfig, path: Path | None = None) -> None:
            target = path or config_file
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(config.model_dump(mode="json", by_alias=True)),
                encoding="utf-8",
            )

        save_config.side_effect = _save
        yield config_file


def test_onboard_fresh_install_creates_only_standalone_config(mock_config_path: Path) -> None:
    result = runner.invoke(app, ["onboard"])

    assert result.exit_code == 0
    assert "Created config" in result.stdout
    assert "TerraAgent is ready" in result.stdout
    assert mock_config_path.is_file()
    payload = json.loads(mock_config_path.read_text(encoding="utf-8"))
    assert "runtime" in payload
    assert "terraagent" not in payload
    assert "cron" not in payload
    assert "dream" not in payload
    assert "workspace" not in payload["agents"]["defaults"]


def test_onboard_existing_config_refreshes_without_overwrite(mock_config_path: Path) -> None:
    mock_config_path.parent.mkdir(parents=True)
    mock_config_path.write_text('{"existing": true}', encoding="utf-8")

    result = runner.invoke(app, ["onboard"], input="n\n")

    assert result.exit_code == 0
    assert "TerraAgentConfig already exists" in result.stdout
    assert "existing values preserved" in result.stdout


def test_onboard_existing_config_can_reset_to_defaults(mock_config_path: Path) -> None:
    mock_config_path.parent.mkdir(parents=True)
    mock_config_path.write_text('{"existing": true}', encoding="utf-8")

    result = runner.invoke(app, ["onboard"], input="y\n")

    assert result.exit_code == 0
    assert "TerraAgentConfig reset to defaults" in result.stdout


def test_onboard_help_has_no_legacy_workspace_option() -> None:
    result = runner.invoke(app, ["onboard", "--help"])

    assert result.exit_code == 0
    output = _strip_ansi(result.stdout)
    assert "--config" in output
    assert "--wizard" in output
    assert "--workspace" not in output


def test_onboard_wizard_discard_does_not_save(
    mock_config_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from terraagent.cli.onboard import OnboardResult

    monkeypatch.setattr(
        "terraagent.cli.onboard.run_onboard",
        lambda initial_config: OnboardResult(
            config=initial_config,
            should_save=False,
        ),
    )

    result = runner.invoke(app, ["onboard", "--wizard"])

    assert result.exit_code == 0
    assert "No changes were saved" in result.stdout
    assert not mock_config_path.exists()


def test_onboard_uses_explicit_config_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "instance" / "config.json"
    monkeypatch.setattr("terraagent.channels.registry.discover_all", lambda: {})

    result = runner.invoke(app, ["onboard", "--config", str(config_path)])

    assert result.exit_code == 0
    TerraAgentConfig.model_validate_json(config_path.read_text(encoding="utf-8"))
    assert str(config_path.resolve()) in _strip_ansi(result.stdout).replace("\n", "")


def test_onboard_wizard_preserves_explicit_config_in_next_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from terraagent.cli.onboard import OnboardResult

    config_path = tmp_path / "instance" / "config.json"
    monkeypatch.setattr(
        "terraagent.cli.onboard.run_onboard",
        lambda initial_config: OnboardResult(
            config=initial_config,
            should_save=True,
        ),
    )
    monkeypatch.setattr("terraagent.channels.registry.discover_all", lambda: {})

    result = runner.invoke(
        app,
        ["onboard", "--wizard", "--config", str(config_path)],
    )

    assert result.exit_code == 0
    output = _strip_ansi(result.stdout).replace("\n", "")
    resolved = str(config_path.resolve())
    assert f'terraagent agent -m "Hello!" --config {resolved}' in output
    assert f"terraagent gateway --config {resolved}" in output


def test_migrate_converts_legacy_config_and_reports_removed_features(tmp_path: Path) -> None:
    source = tmp_path / ".nanobot" / "config.json"
    destination = tmp_path / ".terraagent" / "config.json"
    source.parent.mkdir(parents=True)
    source.write_text(
        json.dumps(
            {
                "terraagent": {
                    "enabled": True,
                    "enabledChannels": ["websocket"],
                    "dataRoot": str(tmp_path / "data"),
                },
                "agents": {
                    "defaults": {
                        "botName": "nanobot",
                        "workspace": "~/.nanobot/workspace",
                        "memoryWindow": 42,
                        "dream": {"enabled": True},
                    }
                },
                "cron": {"enabled": True},
                "tools": {"restrictToWorkspace": True},
            }
        ),
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "migrate",
            "--source",
            str(source),
            "--destination",
            str(destination),
        ],
    )

    assert result.exit_code == 0
    assert destination.is_file()
    assert list(source.parent.glob("config.json.backup-*"))
    migrated = json.loads(destination.read_text(encoding="utf-8"))
    assert migrated["runtime"]["dataRoot"] == str(tmp_path / "data")
    assert "enabled" not in migrated["runtime"]
    assert "enabledChannels" not in migrated["runtime"]
    assert migrated["agents"]["defaults"]["botName"] == "TerraAgent"
    assert "workspace" not in migrated["agents"]["defaults"]
    assert "cron" not in migrated
    assert "Dream state, MEMORY.md" in result.stdout


def test_migrate_refuses_to_overwrite_destination_without_force(tmp_path: Path) -> None:
    source = tmp_path / "legacy.json"
    destination = tmp_path / "config.json"
    source.write_text("{}", encoding="utf-8")
    destination.write_text("{}", encoding="utf-8")

    result = runner.invoke(
        app,
        ["migrate", "--source", str(source), "--destination", str(destination)],
    )

    assert result.exit_code == 1
    assert "pass --force" in " ".join(result.stdout.split())


@pytest.fixture
def mock_agent_runtime(tmp_path: Path):
    config = TerraAgentConfig()
    config.runtime.data_root = str(tmp_path / "data")
    config.runtime.sandbox_runner_mode = "local"
    bus = MagicMock()
    agent_loop = MagicMock()
    agent_loop.channels_config = config.channels
    agent_loop.process_direct = AsyncMock(
        return_value=OutboundMessage(
            channel="cli",
            chat_id="direct",
            content="mock-response",
        )
    )
    agent_loop.close_mcp = AsyncMock(return_value=None)

    with (
        patch(
            "terraagent.cli.commands._load_runtime_config",
            return_value=config,
        ) as load_runtime_config,
        patch("terraagent.bus.queue.MessageBus", return_value=bus),
        patch(
            "terraagent.cli.commands.TerraAgentLoop.from_config",
            return_value=agent_loop,
        ) as from_config,
        patch("terraagent.cli.commands._print_agent_response") as print_response,
    ):
        yield {
            "config": config,
            "bus": bus,
            "agent_loop": agent_loop,
            "load_runtime_config": load_runtime_config,
            "from_config": from_config,
            "print_response": print_response,
        }


def test_agent_help_has_config_without_legacy_workspace_option() -> None:
    result = runner.invoke(app, ["agent", "--help"])

    assert result.exit_code == 0
    output = _strip_ansi(result.stdout)
    assert "--config" in output
    assert "--workspace" not in output


def test_agent_uses_standalone_runtime_config(mock_agent_runtime: dict[str, object]) -> None:
    result = runner.invoke(app, ["agent", "-m", "hello"])

    assert result.exit_code == 0
    mock_agent_runtime["load_runtime_config"].assert_called_once_with(None)
    mock_agent_runtime["from_config"].assert_called_once_with(
        mock_agent_runtime["config"],
        mock_agent_runtime["bus"],
    )
    mock_agent_runtime["agent_loop"].process_direct.assert_awaited_once()
    mock_agent_runtime["print_response"].assert_called_once_with(
        "mock-response",
        render_markdown=True,
        metadata={},
    )


def test_agent_forwards_explicit_config_path(mock_agent_runtime: dict[str, object]) -> None:
    result = runner.invoke(app, ["agent", "-m", "hello", "-c", "/tmp/custom.json"])

    assert result.exit_code == 0
    mock_agent_runtime["load_runtime_config"].assert_called_once_with("/tmp/custom.json")


def test_load_runtime_config_sets_resolved_active_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from terraagent.cli.commands import _load_runtime_config

    config_file = tmp_path / "instance" / "config.json"
    config_file.parent.mkdir(parents=True)
    config_file.write_text("{}", encoding="utf-8")
    config = TerraAgentConfig()
    seen: dict[str, Path] = {}
    monkeypatch.setattr(
        "terraagent.config.loader.set_config_path",
        lambda path: seen.__setitem__("path", path),
    )
    monkeypatch.setattr("terraagent.config.loader.load_config", lambda _path=None: config)
    monkeypatch.setattr("terraagent.config.loader.resolve_config_env_vars", lambda value: value)

    loaded = _load_runtime_config(str(config_file))

    assert loaded is config
    assert seen["path"] == config_file.resolve()


def test_runtime_session_manager_receives_only_runtime_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from terraagent.cli.commands import _make_runtime_session_manager

    config = TerraAgentConfig()
    constructor = MagicMock(return_value=object())
    monkeypatch.setattr(
        "terraagent.session.manager.TerraAgentSessionManager",
        constructor,
    )

    _make_runtime_session_manager(config)

    constructor.assert_called_once_with(config.runtime)


def test_gateway_delegates_config_and_cli_port() -> None:
    config = TerraAgentConfig()
    with (
        patch("terraagent.cli.commands._load_runtime_config", return_value=config) as load,
        patch("terraagent.cli.commands._run_gateway") as run_gateway,
    ):
        result = runner.invoke(
            app,
            ["gateway", "--config", "/tmp/terra.json", "--port", "18792"],
        )

    assert result.exit_code == 0
    load.assert_called_once_with("/tmp/terra.json")
    run_gateway.assert_called_once_with(config, port=18792)


def test_gateway_help_has_no_legacy_workspace_or_dream_options() -> None:
    result = runner.invoke(app, ["gateway", "--help"])

    assert result.exit_code == 0
    output = _strip_ansi(result.stdout)
    assert "--config" in output
    assert "--port" in output
    assert "--workspace" not in output
    assert "dream" not in output.lower()


class _FakeApiApp:
    def __init__(self) -> None:
        self.on_startup: list[object] = []
        self.on_cleanup: list[object] = []


def _invoke_serve(
    config: TerraAgentConfig,
    args: list[str],
) -> tuple[object, MagicMock, MagicMock, MagicMock]:
    pytest.importorskip("aiohttp")
    bus = object()
    session_manager = object()
    agent_loop = MagicMock()
    agent_loop._connect_mcp = AsyncMock(return_value=None)
    agent_loop.close_mcp = AsyncMock(return_value=None)
    api_app = _FakeApiApp()

    with (
        patch("terraagent.cli.commands._load_runtime_config", return_value=config),
        patch("terraagent.bus.queue.MessageBus", return_value=bus),
        patch(
            "terraagent.cli.commands._make_runtime_session_manager",
            return_value=session_manager,
        ) as make_sessions,
        patch(
            "terraagent.cli.commands.TerraAgentLoop.from_config",
            return_value=agent_loop,
        ) as from_config,
        patch("terraagent.api.server.create_app", return_value=api_app) as create_app,
        patch("aiohttp.web.run_app") as run_app,
    ):
        result = runner.invoke(app, ["serve", *args])

    assert result.exit_code == 0
    make_sessions.assert_called_once_with(config)
    from_config.assert_called_once_with(
        config,
        bus,
        session_manager=session_manager,
    )
    return result, create_app, run_app, agent_loop


def test_serve_uses_api_config_defaults() -> None:
    config = TerraAgentConfig()
    config.api.host = "127.0.0.2"
    config.api.port = 18900
    config.api.timeout = 45.0

    _result, create_app, run_app, _agent_loop = _invoke_serve(config, [])

    create_app.assert_called_once()
    assert create_app.call_args.kwargs == {
        "model_name": config.resolve_preset().model,
        "request_timeout": 45.0,
    }
    assert run_app.call_args.kwargs["host"] == "127.0.0.2"
    assert run_app.call_args.kwargs["port"] == 18900


def test_serve_cli_options_override_api_config() -> None:
    config = TerraAgentConfig()
    config.api.host = "127.0.0.2"
    config.api.port = 18900
    config.api.timeout = 45.0

    _result, create_app, run_app, _agent_loop = _invoke_serve(
        config,
        ["--host", "127.0.0.1", "--port", "18901", "--timeout", "46"],
    )

    assert create_app.call_args.kwargs["request_timeout"] == 46.0
    assert run_app.call_args.kwargs["host"] == "127.0.0.1"
    assert run_app.call_args.kwargs["port"] == 18901


def test_status_reports_runtime_data_and_sandbox_runner(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    config = TerraAgentConfig()
    config.runtime.data_root = "/srv/terraagent-data"
    config.runtime.sandbox_runner_url = "http://runner:8787"
    with (
        patch("terraagent.config.loader.get_config_path", return_value=config_path),
        patch("terraagent.config.loader.load_config", return_value=config),
    ):
        result = runner.invoke(app, ["status"])

    assert result.exit_code == 0
    assert "Data root: /srv/terraagent-data" in result.stdout
    assert "Sandbox runner: http://runner:8787" in result.stdout


def test_provider_login_rejects_unknown_provider() -> None:
    result = runner.invoke(app, ["provider", "login", "not-a-real-provider"])

    assert result.exit_code == 1
    assert "Unknown OAuth provider" in result.stdout


def test_provider_logout_rejects_unknown_provider() -> None:
    result = runner.invoke(app, ["provider", "logout", "not-a-real-provider"])

    assert result.exit_code == 1
    assert "Unknown OAuth provider" in result.stdout


def test_channels_login_requires_channel_name() -> None:
    result = runner.invoke(app, ["channels", "login"])

    assert result.exit_code == 2
