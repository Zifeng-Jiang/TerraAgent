"""Runner-owned discovery of recent proactive-delivery targets."""

from __future__ import annotations

from pathlib import Path

from terraagent.config.schema import RuntimeConfig
from terraagent.gateway.targets import TerraAgentGatewayTargetRepository
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.session.manager import TerraAgentSessionManager


def _save_session(
    manager: TerraAgentSessionManager,
    config: RuntimeConfig,
    *,
    channel: str,
    sender_id: str,
    chat_id: str,
    content: str,
) -> None:
    key = f"{channel}:{chat_id}"
    context = TerraAgentRunContext.from_config(
        config,
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=key,
    )
    token = bind_terraagent_context(context)
    try:
        session = manager.get_or_create(key)
        session.add_message("user", content)
        manager.save(session)
    finally:
        reset_terraagent_context(token)


def test_recent_targets_preserve_raw_multi_user_identity(tmp_path: Path) -> None:
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        sandbox_runner_mode="local",
    )
    manager = TerraAgentSessionManager(config)
    _save_session(
        manager,
        config,
        channel="telegram",
        sender_id="alice",
        chat_id="chat-a",
        content="first",
    )
    _save_session(
        manager,
        config,
        channel="matrix",
        sender_id="@bob:matrix.example",
        chat_id="!room:matrix.example",
        content="second",
    )

    targets = TerraAgentGatewayTargetRepository(
        config,
        sandbox_client=manager._runner,
    ).recent()

    assert {
        (target.channel, target.sender_id, target.chat_id, target.session_key)
        for target in targets
    } == {
        ("telegram", "alice", "chat-a", "telegram:chat-a"),
        (
            "matrix",
            "@bob:matrix.example",
            "!room:matrix.example",
            "matrix:!room:matrix.example",
        ),
    }


def test_first_enabled_skips_sessions_for_disabled_channels(tmp_path: Path) -> None:
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        sandbox_runner_mode="local",
    )
    manager = TerraAgentSessionManager(config)
    _save_session(
        manager,
        config,
        channel="telegram",
        sender_id="alice",
        chat_id="chat-a",
        content="telegram",
    )
    _save_session(
        manager,
        config,
        channel="slack",
        sender_id="bob",
        chat_id="chat-b",
        content="slack",
    )
    repository = TerraAgentGatewayTargetRepository(
        config,
        sandbox_client=manager._runner,
    )

    target = repository.first_enabled(["telegram"])

    assert target is not None
    assert target.channel == "telegram"
    assert target.sender_id == "alice"


def test_named_heartbeat_session_does_not_overwrite_target_chat(tmp_path: Path) -> None:
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        sandbox_runner_mode="local",
    )
    manager = TerraAgentSessionManager(config)
    _save_session(
        manager,
        config,
        channel="telegram",
        sender_id="alice",
        chat_id="chat-a",
        content="chat message",
    )
    heartbeat_context = TerraAgentRunContext.from_config(
        config,
        sender_id="alice",
        chat_id="chat-a",
        session_key="heartbeat",
    )
    token = bind_terraagent_context(heartbeat_context)
    try:
        heartbeat = manager.get_or_create("heartbeat")
        heartbeat.add_message("user", "heartbeat task")
        manager.save(heartbeat)
        chat_payload = manager.read_session_file("telegram:chat-a")
        heartbeat_payload = manager.read_session_file("heartbeat")
    finally:
        reset_terraagent_context(token)

    assert chat_payload is not None
    assert heartbeat_payload is not None
    assert chat_payload["messages"][0]["content"] == "chat message"
    assert heartbeat_payload["messages"][0]["content"] == "heartbeat task"
