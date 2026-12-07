"""Heartbeat delivery must re-enter the target user's runner-backed session."""

from contextlib import contextmanager
from pathlib import Path

from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.session.manager import TerraAgentSessionManager


def _session_runtime(
    tmp_path: Path,
    *,
    sender_id: str,
    chat_id: str,
) -> tuple[TerraAgentSessionManager, TerraAgentRunContext]:
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        sandbox_runner_mode="local",
    )
    key = f"telegram:{chat_id}"
    return (
        TerraAgentSessionManager(config),
        TerraAgentRunContext.from_config(
            config,
            sender_id=sender_id,
            chat_id=chat_id,
            session_key=key,
        ),
    )


@contextmanager
def _bound(context: TerraAgentRunContext):
    token = bind_terraagent_context(context)
    try:
        yield
    finally:
        reset_terraagent_context(token)


class TestHeartbeatContextBridge:
    """Delivered proactive messages remain visible to the user's next turn."""

    def test_notify_injects_into_channel_session(self, tmp_path: Path) -> None:
        manager, context = _session_runtime(
            tmp_path,
            sender_id="user-12345",
            chat_id="12345",
        )
        key = "telegram:12345"

        with _bound(context):
            session = manager.get_or_create(key)
            session.add_message("user", "hello earlier")
            manager.save(session)

            session = manager.get_or_create(key)
            session.add_message(
                "assistant",
                "3 new emails — invoice, meeting, proposal.",
                _channel_delivery=True,
            )
            manager.save(session)
            manager.invalidate(key)

            history = manager.get_or_create(key).get_history(max_messages=0)

        assert [message["role"] for message in history] == ["user", "assistant"]
        assert "3 new emails" in history[-1]["content"]

    def test_reply_after_injection_has_context(self, tmp_path: Path) -> None:
        manager, context = _session_runtime(
            tmp_path,
            sender_id="user-12345",
            chat_id="12345",
        )
        key = "telegram:12345"

        with _bound(context):
            session = manager.get_or_create(key)
            session.add_message("user", "Hey")
            session.add_message("assistant", "Hi there!")
            manager.save(session)

            session = manager.get_or_create(key)
            session.add_message(
                "assistant",
                "If you want, I can mark that email as read.",
                _channel_delivery=True,
            )
            manager.save(session)

            session = manager.get_or_create(key)
            session.add_message("user", "Sure")
            manager.save(session)
            manager.invalidate(key)
            history = manager.get_or_create(key).get_history(max_messages=0)

        assert [message["role"] for message in history] == [
            "user",
            "assistant",
            "assistant",
            "user",
        ]
        assert "mark that email" in history[2]["content"]
        assert history[3]["content"] == "Sure"

    def test_injection_appends_without_corrupting_history(self, tmp_path: Path) -> None:
        manager, context = _session_runtime(
            tmp_path,
            sender_id="user-12345",
            chat_id="12345",
        )
        key = "telegram:12345"

        with _bound(context):
            session = manager.get_or_create(key)
            session.add_message("user", "What time is it?")
            session.add_message("assistant", "It's 2pm.")
            session.add_message("user", "Thanks")
            manager.save(session)

            session.add_message(
                "assistant",
                "You have a meeting in 30 minutes.",
                _channel_delivery=True,
            )
            manager.save(session)
            manager.invalidate(key)
            history = manager.get_or_create(key).get_history(max_messages=0)

        assert [message["role"] for message in history] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert "meeting in 30 minutes" in history[-1]["content"]

    def test_reply_to_first_delivery_keeps_context(self, tmp_path: Path) -> None:
        manager, context = _session_runtime(
            tmp_path,
            sender_id="user-99999",
            chat_id="99999",
        )
        key = "telegram:99999"

        with _bound(context):
            session = manager.get_or_create(key)
            session.add_message(
                "assistant",
                "Weather alert: sandstorm expected at 4pm.",
                _channel_delivery=True,
            )
            session.add_message("user", "Sure")
            manager.save(session)
            manager.invalidate(key)
            history = manager.get_or_create(key).get_history(max_messages=0)

        assert len(history) == 2
        assert history[0]["role"] == "assistant"
        assert "sandstorm" in history[0]["content"]
        assert history[1] == {"role": "user", "content": "Sure"}
