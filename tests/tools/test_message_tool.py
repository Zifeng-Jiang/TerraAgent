from __future__ import annotations

from pathlib import Path

import pytest

from terraagent.agent.tools.context import RequestContext
from terraagent.agent.tools.message import MessageTool
from terraagent.bus.events import OutboundMessage
from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)


def _runtime(tmp_path: Path) -> tuple[RuntimeConfig, TerraAgentRunContext]:
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        sandbox_runner_mode="local",
    )
    context = TerraAgentRunContext.from_config(
        config,
        sender_id="user-a",
        chat_id="chat-1",
        session_key="websocket:chat-1",
        create_layout=True,
    )
    return config, context


@pytest.mark.asyncio
async def test_message_tool_returns_error_when_no_target_context() -> None:
    assert await MessageTool().execute(content="test") == (
        "Error: No target channel/chat specified"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    ["not a list", [["ok"], "row-not-a-list"], [["ok", 42]], [[None]]],
)
async def test_message_tool_rejects_malformed_buttons(bad) -> None:
    result = await MessageTool().execute(
        content="hi",
        channel="telegram",
        chat_id="1",
        buttons=bad,
    )
    assert result == "Error: buttons must be a list of list of strings"


@pytest.mark.asyncio
async def test_message_tool_marks_requested_channel_delivery() -> None:
    sent: list[OutboundMessage] = []

    async def send(msg: OutboundMessage) -> None:
        sent.append(msg)

    tool = MessageTool(send_callback=send)
    await tool.execute(content="normal", channel="telegram", chat_id="1")
    token = tool.set_record_channel_delivery(True)
    try:
        await tool.execute(content="proactive", channel="telegram", chat_id="1")
    finally:
        tool.reset_record_channel_delivery(token)

    assert sent[0].metadata == {}
    assert sent[1].metadata == {"_record_channel_delivery": True}


@pytest.mark.asyncio
async def test_message_tool_inherits_metadata_only_for_same_target() -> None:
    sent: list[OutboundMessage] = []

    async def send(msg: OutboundMessage) -> None:
        sent.append(msg)

    tool = MessageTool(send_callback=send)
    metadata = {"slack": {"thread_ts": "111.222", "channel_type": "channel"}}
    tool.set_context(RequestContext(channel="slack", chat_id="C123", metadata=metadata))

    await tool.execute(content="thread reply")
    await tool.execute(content="other", channel="slack", chat_id="C999")

    assert sent[0].metadata == metadata
    assert sent[1].metadata == {}


@pytest.mark.asyncio
async def test_same_websocket_attachment_keeps_stable_sandbox_ref(tmp_path: Path) -> None:
    config, context = _runtime(tmp_path)
    source = context.layout.session_root / "assets" / "map.png"
    source.write_bytes(b"png")
    sent: list[OutboundMessage] = []

    async def send(msg: OutboundMessage) -> None:
        sent.append(msg)

    tool = MessageTool(send_callback=send, runtime_config=config)
    tool.set_context(RequestContext(channel="websocket", chat_id="chat-1", metadata={}))
    tool.start_turn()
    token = bind_terraagent_context(context)
    try:
        result = await tool.execute(content="map", media=["assets/map.png"])
    finally:
        reset_terraagent_context(token)

    assert result == "Message sent to websocket:chat-1 with 1 attachments"
    assert sent[0].media == ["assets/map.png"]
    assert sent[0].metadata == {"_record_channel_delivery": True}
    assert tool.turn_delivered_media_paths() == ["assets/map.png"]
    tool.start_turn()
    assert tool.turn_delivered_media_paths() == []


@pytest.mark.asyncio
async def test_cross_channel_attachment_is_read_via_runner_then_staged_locally(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, context = _runtime(tmp_path)
    source = context.layout.session_root / "assets" / "report.pdf"
    source.write_bytes(b"pdf-content")
    outbound_root = tmp_path / "outbound"
    monkeypatch.setattr(
        "terraagent.agent.tools.message.get_media_dir",
        lambda _channel=None: outbound_root,
    )
    sent: list[OutboundMessage] = []

    async def send(msg: OutboundMessage) -> None:
        sent.append(msg)

    tool = MessageTool(send_callback=send, runtime_config=config)
    tool.set_context(RequestContext(channel="websocket", chat_id="chat-1", metadata={}))
    token = bind_terraagent_context(context)
    try:
        result = await tool.execute(
            content="report",
            channel="telegram",
            chat_id="tg-user",
            media=["/workspace/sessions/chat-1/assets/report.pdf"],
        )
    finally:
        reset_terraagent_context(token)

    assert result == "Message sent to telegram:tg-user with 1 attachments"
    staged = Path(sent[0].media[0])
    assert staged.parent == outbound_root
    assert staged.read_bytes() == b"pdf-content"
    assert staged != source
    assert tool.turn_delivered_media_paths() == []


@pytest.mark.asyncio
async def test_message_tool_rejects_host_paths_and_other_session_refs(tmp_path: Path) -> None:
    config, context = _runtime(tmp_path)
    sent: list[OutboundMessage] = []

    async def send(msg: OutboundMessage) -> None:
        sent.append(msg)

    tool = MessageTool(send_callback=send, runtime_config=config)
    token = bind_terraagent_context(context)
    try:
        host_result = await tool.execute(
            content="bad",
            channel="telegram",
            chat_id="1",
            media=["/tmp/secret.txt"],
        )
        cross_result = await tool.execute(
            content="bad",
            channel="telegram",
            chat_id="1",
            media=["/workspace/sessions/other/assets/map.png"],
        )
    finally:
        reset_terraagent_context(token)

    assert "media path is not allowed" in host_result
    assert "media path is not allowed" in cross_result
    assert sent == []


@pytest.mark.asyncio
async def test_message_tool_passes_through_remote_urls() -> None:
    sent: list[OutboundMessage] = []

    async def send(msg: OutboundMessage) -> None:
        sent.append(msg)

    tool = MessageTool(send_callback=send)
    await tool.execute(
        content="remote",
        channel="telegram",
        chat_id="1",
        media=["https://example.com/image.png"],
    )
    assert sent[0].media == ["https://example.com/image.png"]


@pytest.mark.asyncio
async def test_message_tool_rejects_wrong_explicit_websocket_chat() -> None:
    sent: list[OutboundMessage] = []

    async def send(msg: OutboundMessage) -> None:
        sent.append(msg)

    tool = MessageTool(send_callback=send)
    tool.set_context(RequestContext(channel="websocket", chat_id="chat-1", metadata={}))
    result = await tool.execute(
        content="bad target",
        channel="websocket",
        chat_id="chat-2",
    )
    assert result.startswith("Error: chat_id does not match")
    assert sent == []
