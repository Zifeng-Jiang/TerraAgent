"""Tests for TerraAgent LLM prompt assembly (time + goal suffix, no identity metadata)."""

from __future__ import annotations

from pathlib import Path

from terraagent.agent.context import TerraAgentContextBuilder
from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.session.goal_state import GOAL_STATE_KEY


def _config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
        bundled_skills=["summarize"],
    )


def _ctx(config: RuntimeConfig, sender_id: str = "abc123", chat_id: str = "chat-1") -> TerraAgentRunContext:
    return TerraAgentRunContext.from_config(
        config,
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=f"websocket:{chat_id}",
    )


def _builder(config: RuntimeConfig) -> TerraAgentContextBuilder:
    return TerraAgentContextBuilder(config=config)


def test_build_messages_includes_time_only_suffix(tmp_path: Path) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config, sender_id="secret-user", chat_id="secret-chat")
    token = bind_terraagent_context(ctx)
    try:
        messages = _builder(config).build_messages(
            [],
            "hello",
            channel="websocket",
            chat_id=ctx.chat_id,
            sender_id=ctx.sender_id,
        )
    finally:
        reset_terraagent_context(token)

    user_content = str(messages[-1]["content"])
    assert "hello" in user_content
    assert "Current Time:" in user_content
    assert TerraAgentContextBuilder._RUNTIME_CONTEXT_TAG not in user_content
    assert "Sender ID:" not in user_content
    assert "Chat ID:" not in user_content
    assert "Channel:" not in user_content
    assert "secret-user" not in user_content
    assert "secret-chat" not in user_content


def test_build_messages_includes_active_goal_in_suffix(tmp_path: Path) -> None:
    config = _config(tmp_path)
    meta = {
        GOAL_STATE_KEY: {
            "status": "active",
            "objective": "Analyze NDVI for AOI X.",
            "ui_summary": "NDVI run",
        },
    }
    messages = _builder(config).build_messages(
        [],
        "continue",
        channel="websocket",
        chat_id="chat-1",
        sender_id="user-1",
        session_metadata=meta,
    )
    user_content = str(messages[-1]["content"])
    assert "Goal (active):" in user_content
    assert "Analyze NDVI for AOI X." in user_content
    assert "Summary: NDVI run" in user_content
    assert user_content.index("continue") < user_content.index("Current Time:")


def test_system_prompt_excludes_runtime_context_and_identity(tmp_path: Path) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config, sender_id="secret-user", chat_id="secret-chat")
    token = bind_terraagent_context(ctx)
    try:
        prompt = _builder(config).build_system_prompt(channel="websocket")
    finally:
        reset_terraagent_context(token)

    assert TerraAgentContextBuilder._RUNTIME_CONTEXT_TAG not in prompt
    assert "Sender ID:" not in prompt
    assert "Chat ID:" not in prompt
    assert "Channel:" not in prompt
    assert "secret-user" not in prompt
    assert "/workspace/sessions/secret-chat" in prompt
    assert "/workspace/public/datasets/" in prompt
    assert "mining/" in prompt
    assert "## Tool Selection" in prompt
    assert "Empty `data/` or `work/`" in prompt
    assert "STAR.VISION" in prompt
    assert "I am TerraAgent" in prompt
