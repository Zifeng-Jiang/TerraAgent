"""Contracts for web search and sandbox-runner search registration."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from terraagent.agent.loop import TerraAgentLoop
from terraagent.agent.subagent import TerraAgentSubagentManager
from terraagent.agent.tools.web import WebSearchTool
from terraagent.bus.queue import MessageBus
from terraagent.config.schema import RuntimeConfig, WebSearchConfig


@pytest.mark.asyncio
async def test_web_search_tool_refreshes_dynamic_config_loader(monkeypatch) -> None:
    tool = WebSearchTool(
        config=WebSearchConfig(provider="brave"),
        config_loader=lambda: WebSearchConfig(provider="duckduckgo", max_results=3),
    )

    async def fake_duckduckgo(self, query: str, n: int) -> str:
        return f"{self.config.provider}:{query}:{n}"

    monkeypatch.setattr(WebSearchTool, "_search_duckduckgo", fake_duckduckgo)
    assert await tool.execute("terraagent") == "duckduckgo:terraagent:3"


def _provider() -> MagicMock:
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    return provider


def test_main_agent_registers_sandbox_grep(tmp_path) -> None:
    loop = TerraAgentLoop(
        bus=MessageBus(),
        provider=_provider(),
        runtime_config=RuntimeConfig(data_root=str(tmp_path), sandbox_runner_mode="local"),
    )
    assert "grep" in loop.tools.tool_names


def test_subagent_registers_sandbox_grep(tmp_path) -> None:
    manager = TerraAgentSubagentManager(
        provider=_provider(),
        bus=MessageBus(),
        max_tool_result_chars=16_000,
        runtime_config=RuntimeConfig(data_root=str(tmp_path), sandbox_runner_mode="local"),
    )
    assert "grep" in manager._build_tools().tool_names


def test_subagent_prompt_respects_disabled_skills(tmp_path) -> None:
    manager = TerraAgentSubagentManager(
        provider=_provider(),
        bus=MessageBus(),
        max_tool_result_chars=16_000,
        disabled_skills=["weather"],
        runtime_config=RuntimeConfig(data_root=str(tmp_path), sandbox_runner_mode="local"),
    )
    assert "### weather" not in manager._build_subagent_prompt().lower()
