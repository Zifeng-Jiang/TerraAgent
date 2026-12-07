"""Contracts for TerraAgent tool discovery and construction."""

from __future__ import annotations

from unittest.mock import MagicMock

from terraagent.agent.tools.context import ToolContext
from terraagent.agent.tools.loader import ToolLoader
from terraagent.agent.tools.registry import ToolRegistry
from terraagent.config.schema import RuntimeConfig, ToolsConfig
from terraagent.sandbox.config import TerraAgentSandboxExecConfig
from terraagent.sandbox.registry import register_terraagent_tools


def test_tool_context_has_no_host_workspace_or_legacy_services() -> None:
    fields = set(ToolContext.__dataclass_fields__)
    assert "workspace" not in fields
    assert "cron_service" not in fields
    assert "file_state_store" not in fields
    assert "image_generation_provider_configs" not in fields


def test_discovery_contains_only_live_in_process_tools() -> None:
    names = {tool_type.__name__ for tool_type in ToolLoader().discover()}
    assert {"MessageTool", "SpawnTool", "LongTaskTool", "WebSearchTool", "WebFetchTool"} <= names
    assert not names & {
        "ExecTool",
        "ReadFileTool",
        "WriteFileTool",
        "EditFileTool",
        "NotebookEditTool",
        "ImageGenerationTool",
        "MyTool",
    }


def test_tools_config_uses_sandbox_runner_exec_policy() -> None:
    config = ToolsConfig()
    assert isinstance(config.exec, TerraAgentSandboxExecConfig)
    assert not hasattr(config, "restrict_to_workspace")
    assert not hasattr(config, "image_generation")
    assert not hasattr(config, "my")


def test_single_registry_exposes_sandbox_tools_and_no_legacy_tools(tmp_path) -> None:
    runtime = RuntimeConfig(data_root=str(tmp_path), sandbox_runner_mode="local")
    registry = ToolRegistry()
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    names = register_terraagent_tools(
        ctx=ToolContext(config=ToolsConfig(), runtime_config=runtime),
        registry=registry,
        provider=provider,
        model="test-model",
        include_critic=False,
    )
    assert {"read_file", "write_file", "edit_file", "exec_shell", "exec_python"} <= set(names)
    assert not {"exec", "notebook_edit", "generate_image", "my", "cron"} & set(names)
