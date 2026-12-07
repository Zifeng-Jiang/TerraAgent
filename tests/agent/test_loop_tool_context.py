from pathlib import Path
from unittest.mock import MagicMock

import pytest

from terraagent.agent.loop import TerraAgentLoop
from terraagent.agent.tools.context import RequestContext
from terraagent.bus.queue import MessageBus
from terraagent.config.schema import RuntimeConfig
from terraagent.providers.base import LLMResponse, ToolCallRequest
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)


class _ContextRecordingTool:
    name = "context_probe"
    concurrency_safe = False

    def __init__(self) -> None:
        self.contexts: list[dict] = []

    def set_context(self, ctx: RequestContext) -> None:
        self.contexts.append({
            "channel": ctx.channel,
            "chat_id": ctx.chat_id,
            "metadata": ctx.metadata,
            "session_key": ctx.session_key,
        })

    async def execute(self, **_kwargs) -> str:
        return "created"


class _Tools:
    def __init__(self, tool: _ContextRecordingTool) -> None:
        self.tool = tool

    @property
    def tool_names(self) -> list[str]:
        return ["context_probe"]

    def get(self, name: str):
        return self.tool if name == "context_probe" else None

    def get_definitions(self) -> list:
        return []

    def prepare_call(self, name: str, arguments: dict):
        return (self.tool, arguments, None) if name == "context_probe" else (None, arguments, None)


@pytest.mark.asyncio
async def test_loop_hook_preserves_metadata_when_resetting_tool_context(tmp_path: Path) -> None:
    provider = MagicMock()
    calls = {"n": 0}

    async def chat_with_retry(**_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return LLMResponse(
                content=None,
                tool_calls=[ToolCallRequest(id="call_1", name="context_probe", arguments={"action": "add"})],
            )
        return LLMResponse(content="done", tool_calls=[])

    provider.chat_with_retry = chat_with_retry
    provider.get_default_model.return_value = "test-model"

    loop = TerraAgentLoop(
        bus=MessageBus(),
        provider=provider,
        model="test-model",
        runtime_config=RuntimeConfig(
            data_root=str(tmp_path / "data"),
            sandbox_runner_mode="local",
        ),
    )
    context_probe = _ContextRecordingTool()
    loop.tools = _Tools(context_probe)

    metadata = {"slack": {"thread_ts": "111.222", "channel_type": "channel"}}
    context = TerraAgentRunContext.from_config(
        loop.runtime_config,
        sender_id="u1",
        chat_id="C123",
        session_key="slack:C123:111.222",
    )
    token = bind_terraagent_context(context)
    try:
        await loop._run_agent_loop(
            [],
            channel="slack",
            chat_id="C123",
            metadata=metadata,
            session_key="slack:C123:111.222",
        )
    finally:
        reset_terraagent_context(token)

    assert context_probe.contexts[-1] == {
        "channel": "slack",
        "chat_id": "C123",
        "metadata": metadata,
        "session_key": "slack:C123:111.222",
    }
