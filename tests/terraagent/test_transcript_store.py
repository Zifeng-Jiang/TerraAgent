import json
from pathlib import Path

from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.session.transcript import TerraAgentTranscriptStore


class RecordingRunner:
    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []

    def internal_append_jsonl(self, sandbox_path: str, record: dict, context):
        self.calls.append(("append_jsonl", sandbox_path))
        self.files[sandbox_path] = self.files.get(sandbox_path, "") + json.dumps(record) + "\n"

    def internal_read_text(self, sandbox_path: str, context):
        self.calls.append(("read_text", sandbox_path))
        return self.files.get(sandbox_path)

    def internal_delete_file(self, sandbox_path: str, context) -> bool:
        self.calls.append(("delete_file", sandbox_path))
        return self.files.pop(sandbox_path, None) is not None


def _config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )


def _ctx(config: RuntimeConfig, sender_id: str = "abc123", chat_id: str = "chat-1"):
    return TerraAgentRunContext.from_config(
        config,
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=f"websocket:{chat_id}",
    )


def test_transcript_store_append_read_delete(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner()
    store = TerraAgentTranscriptStore(runner)
    ctx = _ctx(config)
    key = f"websocket:{ctx.sender_id}:{ctx.chat_id}"
    token = bind_terraagent_context(ctx)
    try:
        store.append_object(ctx, key, {"event": "user", "text": "hello"}, flush=True)
        lines = store.read_lines(ctx, key)
        assert lines[0]["text"] == "hello"
        response = store.build_response(ctx, key)
        assert response is not None
        assert response["messages"][0]["role"] == "user"
        assert store.delete(ctx, key) is True
        assert store.read_lines(ctx, key) == []
    finally:
        reset_terraagent_context(token)

    assert runner.calls[0] == ("append_jsonl", ctx.layout.sandbox_session_transcript_path)
