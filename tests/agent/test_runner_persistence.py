"""Tests for sandbox-runner-only persistence of oversized tool results."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from terraagent.agent.runner import TerraAgentRunner, TerraAgentRunSpec
from terraagent.config.schema import AgentDefaults, RuntimeConfig
from terraagent.providers.base import LLMResponse, ToolCallRequest
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)

_MAX_TOOL_RESULT_CHARS = AgentDefaults().max_tool_result_chars


def _context(tmp_path: Path) -> TerraAgentRunContext:
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        sandbox_runner_mode="local",
    )
    return TerraAgentRunContext.from_config(
        config,
        sender_id="user-a",
        chat_id="chat-1",
        session_key="websocket:chat-1",
        create_layout=True,
    )


def _provider_and_tools(result: str):
    provider = MagicMock()
    captured_second_call: list[dict] = []
    call_count = 0

    async def chat_with_retry(*, messages, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return LLMResponse(
                content="working",
                tool_calls=[
                    ToolCallRequest(
                        id="call_big",
                        name="list_dir",
                        arguments={"path": "."},
                    )
                ],
                usage={"prompt_tokens": 5, "completion_tokens": 3},
            )
        captured_second_call[:] = messages
        return LLMResponse(content="done", tool_calls=[], usage={})

    provider.chat_with_retry = chat_with_retry
    tools = MagicMock()
    tools.get_definitions.return_value = []
    tools.execute = AsyncMock(return_value=result)
    return provider, tools, captured_second_call


@pytest.mark.asyncio
async def test_runner_persists_large_tool_results_through_sandbox_runner(tmp_path: Path) -> None:
    context = _context(tmp_path)
    provider, tools, captured = _provider_and_tools("x" * 20_000)
    token = bind_terraagent_context(context)
    try:
        result = await TerraAgentRunner(provider).run(
            TerraAgentRunSpec(
                initial_messages=[{"role": "user", "content": "do task"}],
                tools=tools,
                model="test-model",
                max_iterations=2,
                session_key=context.session_key,
                max_tool_result_chars=2_048,
            )
        )
    finally:
        reset_terraagent_context(token)

    assert result.final_content == "done"
    tool_message = next(msg for msg in captured if msg.get("role") == "tool")
    assert "[tool output persisted]" in tool_message["content"]
    assert context.layout.sandbox_tool_results_dir in tool_message["content"]
    assert (context.layout.tool_results_dir / "call_big.txt").read_text() == "x" * 20_000


def test_helper_leaves_no_temp_files_in_runner_data_plane(tmp_path: Path) -> None:
    from terraagent.utils.helpers import maybe_persist_tool_result

    context = _context(tmp_path)
    token = bind_terraagent_context(context)
    try:
        persisted = maybe_persist_tool_result(
            "call_big",
            "x" * 5_000,
            max_chars=64,
        )
    finally:
        reset_terraagent_context(token)

    assert "[tool output persisted]" in persisted
    assert (context.layout.tool_results_dir / "call_big.txt").exists()
    assert list(context.layout.tool_results_dir.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_runner_without_bound_context_truncates_but_never_writes_host_fallback(
    tmp_path: Path,
) -> None:
    provider, tools, captured = _provider_and_tools("x" * 5_000)
    result = await TerraAgentRunner(provider).run(
        TerraAgentRunSpec(
            initial_messages=[{"role": "user", "content": "do task"}],
            tools=tools,
            model="test-model",
            max_iterations=2,
            session_key="test:runner",
            max_tool_result_chars=64,
        )
    )

    assert result.final_content == "done"
    tool_message = next(msg for msg in captured if msg.get("role") == "tool")
    assert "[tool output persisted]" not in tool_message["content"]
    assert "... (truncated)" in tool_message["content"]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_runner_keeps_going_when_tool_result_persistence_fails() -> None:
    provider, tools, captured = _provider_and_tools("tool result")
    runner = TerraAgentRunner(provider)
    with patch(
        "terraagent.agent.runner.maybe_persist_tool_result",
        side_effect=RuntimeError("runner unavailable"),
    ):
        result = await runner.run(
            TerraAgentRunSpec(
                initial_messages=[{"role": "user", "content": "do task"}],
                tools=tools,
                model="test-model",
                max_iterations=2,
                max_tool_result_chars=_MAX_TOOL_RESULT_CHARS,
            )
        )

    assert result.final_content == "done"
    tool_message = next(msg for msg in captured if msg.get("role") == "tool")
    assert tool_message["content"] == "tool result"
