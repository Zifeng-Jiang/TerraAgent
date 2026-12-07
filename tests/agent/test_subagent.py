"""Tests for TerraAgentSubagentManager."""

from unittest.mock import MagicMock

import pytest

from terraagent.agent.subagent import TerraAgentSubagentManager
from terraagent.bus.queue import MessageBus
from terraagent.config.schema import RuntimeConfig
from terraagent.providers.base import LLMProvider
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.sandbox.client import TerraAgentSandboxClient


@pytest.mark.asyncio
async def test_subagent_uses_tool_loader():
    """Verify subagent registers tools via ToolLoader, not hard-coded imports."""
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    sm = TerraAgentSubagentManager(
        provider=provider,
        bus=MessageBus(),
        model="test",
        max_tool_result_chars=16_000,
    )
    tools = sm._build_tools()
    assert tools.has("read_file")
    assert tools.has("write_file")
    assert not tools.has("message")
    assert not tools.has("spawn")


@pytest.mark.asyncio
async def test_subagent_build_tools_isolates_file_read_state(tmp_path):
    """Each registry gets distinct tools backed by the same bound sandbox session."""
    config = RuntimeConfig(data_root=str(tmp_path), sandbox_runner_mode="local")
    context = TerraAgentRunContext.from_config(
        config,
        sender_id="user-1",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    await TerraAgentSandboxClient(config).run(
        "write_file",
        {"path": "note.txt", "content": "hello\n"},
        context,
    )
    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test"
    sm = TerraAgentSubagentManager(
        provider=provider,
        bus=MessageBus(),
        model="test",
        max_tool_result_chars=16_000,
        runtime_config=config,
    )

    first_read = sm._build_tools().get("read_file")
    second_read = sm._build_tools().get("read_file")

    assert first_read is not second_read
    token = bind_terraagent_context(context)
    try:
        assert (await first_read.execute(path="note.txt")).startswith("1| hello")
        assert (await second_read.execute(path="note.txt")).startswith("1| hello")
    finally:
        reset_terraagent_context(token)
