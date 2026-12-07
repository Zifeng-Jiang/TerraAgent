from terraagent.sandbox.worker import _context_from_payload


def test_context_from_payload_uses_history_session_store_path() -> None:
    ctx = _context_from_payload(
        {
            "sender_id": "abc123",
            "chat_id": "chat-1",
            "session_key": "websocket:chat-1",
        }
    )

    assert ctx.layout.session_store_path.as_posix() == (
        "/workspace/sessions/chat-1/history/agent.jsonl"
    )
    assert ctx.layout.sandbox_session_store_path == (
        "/workspace/sessions/chat-1/history/agent.jsonl"
    )
