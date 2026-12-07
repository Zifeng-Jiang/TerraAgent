import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from terraagent.agent.context import TerraAgentContextBuilder
from terraagent.agent.loop import TerraAgentLoop
from terraagent.agent.tools.critic_check import CriticCheckTool
from terraagent.bus.events import InboundMessage, OutboundMessage
from terraagent.bus.queue import MessageBus
from terraagent.channels.websocket import WebSocketChannel, WebSocketConfig
from terraagent.cli.commands import _make_runtime_session_manager
from terraagent.config.schema import RuntimeConfig, TerraAgentConfig
from terraagent.providers.base import GenerationSettings, LLMResponse, ToolCallRequest
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    current_terraagent_context,
    reset_terraagent_context,
)
from terraagent.runtime.user_workspace import (
    TerraAgentPathError,
    resolve_model_sandbox_path,
    resolve_terraagent_paths,
)
from terraagent.session.archive import TerraAgentSessionArchiveStore
from terraagent.session.goal_state import GOAL_STATE_KEY
from terraagent.session.manager import TerraAgentSessionManager


def _config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
        bundled_skills=["summarize"],
    )


def _ctx(config: RuntimeConfig, sender_id: str = "abc123", chat_id: str = "chat-1"):
    return TerraAgentRunContext.from_config(
        config,
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=f"websocket:{chat_id}",
    )


class RecordingRunner:
    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.bytes: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def internal_read_text(self, sandbox_path: str, context):
        self.calls.append(("read_text", sandbox_path))
        return self.files.get(sandbox_path)

    def internal_write_text_atomic(self, sandbox_path: str, content: str, context, *, fsync: bool = False):
        self.calls.append(("write_text_atomic", sandbox_path))
        self.files[sandbox_path] = content

    def internal_append_jsonl(self, sandbox_path: str, record: dict, context):
        self.calls.append(("append_jsonl", sandbox_path))
        self.files[sandbox_path] = self.files.get(sandbox_path, "") + json.dumps(record, ensure_ascii=False) + "\n"

    def internal_delete_file(self, sandbox_path: str, context) -> bool:
        self.calls.append(("delete_file", sandbox_path))
        had_text = self.files.pop(sandbox_path, None) is not None
        had_bytes = self.bytes.pop(sandbox_path, None) is not None
        return had_text or had_bytes

    def internal_glob_files(self, pattern: str, context) -> list[str]:
        self.calls.append(("glob_files", pattern))
        _ = pattern
        return sorted(path for path in self.files if path.endswith("/history/agent.jsonl"))

    def internal_read_bytes(self, sandbox_path: str, context):
        self.calls.append(("read_bytes", sandbox_path))
        return self.bytes.get(sandbox_path)

    def internal_stat_file(self, sandbox_path: str, context) -> dict[str, object]:
        self.calls.append(("stat_file", sandbox_path))
        body = self.bytes.get(sandbox_path)
        return {
            "exists": body is not None,
            "is_file": body is not None,
            "size": len(body) if body is not None else None,
        }

    def internal_write_bytes_atomic(
        self,
        sandbox_path: str,
        content: bytes,
        context,
        *,
        fsync: bool = False,
    ) -> None:
        _ = fsync
        self.calls.append(("write_bytes_atomic", sandbox_path))
        self.bytes[sandbox_path] = content


def test_runtime_has_no_product_mode_switch() -> None:
    assert "enabled" not in RuntimeConfig.model_fields


def test_runtime_session_manager_defaults_to_terraagent(tmp_path: Path) -> None:
    config = TerraAgentConfig()
    config.runtime.data_root = str(tmp_path / "TerraAgent")
    config.runtime.sandbox_runner_mode = "local"

    manager = _make_runtime_session_manager(config)

    assert isinstance(manager, TerraAgentSessionManager)


def test_agent_loop_defaults_to_terraagent_session_manager(tmp_path: Path) -> None:
    config = _config(tmp_path)
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()

    loop = TerraAgentLoop(
        bus=MessageBus(),
        provider=provider,
                model="test-model",
        runtime_config=config,
    )

    assert isinstance(loop.sessions, TerraAgentSessionManager)


def test_run_context_binding_does_not_create_host_layout(tmp_path: Path) -> None:
    config = _config(tmp_path)
    data_root = Path(config.data_root)

    ctx = TerraAgentRunContext.from_config(
        config,
        sender_id="abc123",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )

    assert ctx.layout.user_workspace_root == data_root / "users" / "uid_abc123"
    assert not data_root.exists()


def test_channel_native_ids_keep_identity_but_use_safe_path_components(tmp_path: Path) -> None:
    config = _config(tmp_path)
    sender_id = "@alice:matrix.org"
    chat_id = "!room:matrix.org"

    ctx = _ctx(config, sender_id=sender_id, chat_id=chat_id)
    repeated = _ctx(config, sender_id=sender_id, chat_id=chat_id)

    assert ctx.sender_id == sender_id
    assert ctx.chat_id == chat_id
    assert ctx.layout.sender_component.startswith("taid_")
    assert ctx.layout.chat_component.startswith("taid_")
    assert ctx.layout.sender_component == repeated.layout.sender_component
    assert ctx.layout.chat_component == repeated.layout.chat_component
    assert ctx.layout.user_workspace_root.name == f"uid_{ctx.layout.sender_component}"
    assert ctx.layout.session_root.name == ctx.layout.chat_component
    assert chat_id not in ctx.layout.sandbox_session_root


def test_path_like_external_id_is_encoded_instead_of_traversing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config, sender_id="../other-user", chat_id="../../other-chat")

    assert ctx.layout.sender_component.startswith("taid_")
    assert ctx.layout.chat_component.startswith("taid_")
    assert ctx.layout.user_workspace_root.parent == Path(config.data_root) / "users"
    assert ctx.layout.session_root.parent == ctx.layout.user_workspace_root / "sessions"


@pytest.mark.asyncio
async def test_terraagent_dispatch_keeps_context_for_webui_turn_end(tmp_path: Path) -> None:
    config = _config(tmp_path)
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    bus = MessageBus()
    loop = TerraAgentLoop(
        bus=bus,
        provider=provider,
                model="test-model",
        runtime_config=config,
    )
    msg = InboundMessage(
        channel="websocket",
        sender_id="user-1",
        chat_id="chat-1",
        content="finish this turn",
        metadata={"webui": True},
    )
    ctx = _ctx(config, sender_id=msg.sender_id, chat_id=msg.chat_id)
    token = bind_terraagent_context(ctx)
    try:
        session = loop.sessions.get_or_create(ctx.session_key)
        session.metadata[GOAL_STATE_KEY] = {
            "status": "active",
            "objective": "Finish the task.",
            "ui_summary": "working",
        }
        loop.sessions.save(session)
    finally:
        reset_terraagent_context(token)

    async def fake_process_message(*_args, **_kwargs) -> OutboundMessage:
        assert current_terraagent_context() is not None
        return OutboundMessage(
            channel=msg.channel,
            chat_id=msg.chat_id,
            content="done",
            metadata={},
        )

    loop._process_message = AsyncMock(side_effect=fake_process_message)

    await loop._dispatch(msg)

    assert current_terraagent_context() is None
    turn_end = None
    while bus.outbound_size:
        outbound = await bus.consume_outbound()
        if outbound.metadata.get("_turn_end") is True:
            turn_end = outbound
            break

    assert turn_end is not None
    assert turn_end.metadata["goal_state"] == {
        "active": True,
        "ui_summary": "working",
        "objective": "Finish the task.",
    }


def test_terraagent_path_layout_and_model_policy(tmp_path: Path) -> None:
    config = _config(tmp_path)
    layout = resolve_terraagent_paths(
        data_root=Path(config.data_root),
        public_datasets_root=None,
        sender_id="abc123",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )

    assert layout.user_workspace_root == Path(config.data_root) / "users" / "uid_abc123"
    assert layout.session_root == layout.user_workspace_root / "sessions" / "chat-1"
    assert layout.session_store_path == layout.session_history_dir / "agent.jsonl"

    resolved = resolve_model_sandbox_path("data/a.txt", layout, access="write")
    assert resolved.host_path == layout.session_root / "data" / "a.txt"

    # Public tree (datasets + skills) resolves read-only under the shared public root.
    assert layout.public_root == layout.public_datasets_root.parent
    assert layout.sandbox_public_skills_dir == "/workspace/public/skills"
    pub_ds = resolve_model_sandbox_path("/workspace/public/datasets/mining/x.shp", layout)
    assert pub_ds.read_only is True
    assert pub_ds.host_path == layout.public_root / "datasets" / "mining" / "x.shp"
    pub_skill = resolve_model_sandbox_path(
        "/workspace/public/skills/ESNAD_license_report/SKILL.md", layout
    )
    assert pub_skill.read_only is True
    assert pub_skill.host_path == layout.public_skills_dir / "ESNAD_license_report" / "SKILL.md"
    with pytest.raises(TerraAgentPathError):
        resolve_model_sandbox_path(
            "/workspace/public/skills/x/SKILL.md", layout, access="write"
        )

    with pytest.raises(TerraAgentPathError):
        resolve_model_sandbox_path("/workspace/sessions/other/data/a.txt", layout)
    with pytest.raises(TerraAgentPathError):
        resolve_model_sandbox_path("/workspace/sessions/websocket_chat-1.jsonl", layout)
    with pytest.raises(TerraAgentPathError):
        resolve_model_sandbox_path("history/history.jsonl", layout)
    with pytest.raises(TerraAgentPathError):
        resolve_model_sandbox_path("history/agent.jsonl", layout)


def test_terraagent_session_manager_isolates_sender_id(tmp_path: Path) -> None:
    config = _config(tmp_path)
    manager = TerraAgentSessionManager(config)

    ctx_a = _ctx(config, sender_id="aaa111", chat_id="same-chat")
    token_a = bind_terraagent_context(ctx_a)
    try:
        session = manager.get_or_create("websocket:same-chat")
        session.add_message("user", "from a")
        manager.save(session)
    finally:
        reset_terraagent_context(token_a)

    ctx_b = _ctx(config, sender_id="bbb222", chat_id="same-chat")
    token_b = bind_terraagent_context(ctx_b)
    try:
        session = manager.get_or_create("websocket:same-chat")
        session.add_message("user", "from b")
        manager.save(session)
    finally:
        reset_terraagent_context(token_b)

    assert ctx_a.layout.session_store_path.exists()
    assert ctx_b.layout.session_store_path.exists()
    assert ctx_a.layout.session_store_path != ctx_b.layout.session_store_path
    token_a = bind_terraagent_context(ctx_a)
    try:
        assert "from a" in json.dumps(manager.read_session_file("websocket:same-chat"))
    finally:
        reset_terraagent_context(token_a)
    token_b = bind_terraagent_context(ctx_b)
    try:
        assert "from b" in json.dumps(manager.read_session_file("websocket:same-chat"))
    finally:
        reset_terraagent_context(token_b)


def test_terraagent_session_manager_uses_internal_runner_boundary(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner()
    manager = TerraAgentSessionManager(config, runner_client=runner)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        session = manager.get_or_create("websocket:chat-1")
        session.add_message("user", "through runner")
        manager.save(session)

        assert manager.read_session_file("websocket:chat-1")["messages"][0]["content"] == "through runner"
        rows = manager.list_sessions()
        assert rows[0]["key"] == "websocket:chat-1"
        assert manager.delete_session("websocket:chat-1") is True
    finally:
        reset_terraagent_context(token)

    call_names = [name for name, _path in runner.calls]
    assert "write_text_atomic" in call_names
    assert "read_text" in call_names
    assert "glob_files" in call_names
    assert "delete_file" in call_names


def test_terraagent_context_builder_uses_session_archive_not_memory(tmp_path: Path) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        TerraAgentSessionArchiveStore().append_history("archived finding")
        builder = TerraAgentContextBuilder(config=config)
        prompt = builder.build_system_prompt(channel="websocket")
    finally:
        reset_terraagent_context(token)

    assert "/workspace/sessions/chat-1" in prompt
    assert "# Session Archive" in prompt
    assert "archived finding" in prompt
    assert "# Memory" not in prompt
    assert "# Recent History" not in prompt
    assert "memory/MEMORY.md" not in prompt


def test_terraagent_memory_store_uses_internal_runner_boundary(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner()
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        store = TerraAgentSessionArchiveStore(runner_client=runner)
        store.append_history("runner archive")
        assert store.read_entries()[0]["content"] == "runner archive"
    finally:
        reset_terraagent_context(token)

    assert ("append_jsonl", ctx.layout.sandbox_history_file) in runner.calls
    assert ("write_text_atomic", ctx.layout.sandbox_consolidator_cursor_path) in runner.calls
    assert ("read_text", ctx.layout.sandbox_history_file) in runner.calls


def test_terraagent_tool_result_persistence_uses_sandbox_runner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from terraagent.sandbox.client import TerraAgentSandboxClient
    from terraagent.utils.helpers import maybe_persist_tool_result

    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        persisted = maybe_persist_tool_result(
            "call_big",
            "x" * 5000,
            max_chars=64,
        )
        saved = TerraAgentSandboxClient(config).internal_read_text(
            f"{ctx.layout.sandbox_tool_results_dir}/call_big.txt",
            ctx,
        )
    finally:
        reset_terraagent_context(token)

    assert "[tool output persisted]" in persisted
    assert f"{ctx.layout.sandbox_tool_results_dir}/call_big.txt" in persisted
    assert str(Path(config.data_root)) not in persisted
    assert f"uid_{ctx.sender_id}" not in persisted
    assert saved == "x" * 5000


def test_terraagent_tool_result_persistence_keeps_json_blocks(tmp_path: Path) -> None:
    from terraagent.sandbox.client import TerraAgentSandboxClient
    from terraagent.utils.helpers import maybe_persist_tool_result

    config = _config(tmp_path)
    ctx = _ctx(config)
    blocks = [{"type": "text", "text": "y" * 5000}]
    token = bind_terraagent_context(ctx)
    try:
        persisted = maybe_persist_tool_result(
            "call_blocks",
            blocks,
            max_chars=64,
        )
        saved = TerraAgentSandboxClient(config).internal_read_text(
            f"{ctx.layout.sandbox_tool_results_dir}/call_blocks.json",
            ctx,
        )
    finally:
        reset_terraagent_context(token)

    assert f"{ctx.layout.sandbox_tool_results_dir}/call_blocks.json" in persisted
    assert json.loads(saved or "[]") == blocks


def test_terraagent_tool_registration_replaces_touch_tools(tmp_path: Path) -> None:
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    loop = TerraAgentLoop(
        bus=MessageBus(),
        provider=provider,
                model="test-model",
        runtime_config=_config(tmp_path),
    )

    names = set(loop.tool_names)
    assert {
        "read_file", "write_file", "edit_file", "list_dir", "glob", "grep",
        "exec_shell", "exec_python",
    } <= names
    assert "critic_check" in names
    assert "update_user_profile" in names
    assert "exec" not in names
    assert "notebook_edit" not in names
    assert "generate_image" not in names

    sub_names = set(loop.subagents._build_tools().tool_names)
    assert "exec_shell" in sub_names
    assert "critic_check" not in sub_names
    assert "update_user_profile" not in sub_names
    assert "notebook_edit" not in sub_names
    assert "generate_image" not in sub_names


@pytest.mark.asyncio
async def test_critic_check_max_rounds(tmp_path: Path) -> None:
    config = _config(tmp_path)
    provider = MagicMock()
    provider.chat_with_retry = AsyncMock(
        side_effect=[
            LLMResponse(content='{"passed": false, "feedback": "fix"}'),
            LLMResponse(content='{"passed": true, "feedback": "ok"}'),
        ]
    )
    tool = CriticCheckTool(provider, "critic-model", config)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        first = json.loads(await tool.execute(draft="draft"))
        second = json.loads(await tool.execute(draft="draft2"))
        third = json.loads(await tool.execute(draft="draft3"))
    finally:
        reset_terraagent_context(token)

    assert first["critic_call"] == 1
    assert second["critic_call"] == 2
    assert third["stop_reason"] == "critic_max_rounds"
    assert third["max_rounds_reached"] is True
    assert provider.chat_with_retry.call_count == 2


@pytest.mark.asyncio
async def test_critic_check_accepts_task_and_tool_history_list(tmp_path: Path) -> None:
    config = _config(tmp_path)
    provider = MagicMock()
    provider.chat_with_retry = AsyncMock(
        return_value=LLMResponse(content='{"passed": true, "feedback": "ok"}')
    )
    tool = CriticCheckTool(provider, "critic-model", config)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        result = json.loads(
            await tool.execute(
                task="map flooded fields",
                draft="draft",
                tool_history=[{"tool": "read_file", "path": "data/a.tif"}],
            )
        )
    finally:
        reset_terraagent_context(token)

    payload = json.loads(provider.chat_with_retry.call_args.kwargs["messages"][1]["content"])
    assert payload["task"] == "map flooded fields"
    assert payload["tool_history"] == [{"tool": "read_file", "path": "data/a.tif"}]
    assert result["passed"] is True
    assert ctx.last_critic_passed is True


@pytest.mark.asyncio
async def test_second_failed_critic_sets_turn_stop_reason(tmp_path: Path) -> None:
    config = _config(tmp_path)
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()

    async def chat_with_retry(*, tools=None, messages=None, **_kwargs):
        if tools is None:
            critic_calls = getattr(chat_with_retry, "critic_calls", 0) + 1
            setattr(chat_with_retry, "critic_calls", critic_calls)
            feedback = "fix evidence" if critic_calls == 1 else "still unsupported"
            return LLMResponse(content=json.dumps({"passed": False, "feedback": feedback}))
        main_calls = getattr(chat_with_retry, "main_calls", 0) + 1
        setattr(chat_with_retry, "main_calls", main_calls)
        if main_calls == 1:
            return LLMResponse(
                content="draft",
                tool_calls=[
                    ToolCallRequest(
                        id="critic_1",
                        name="critic_check",
                        arguments={
                            "task": "task",
                            "draft": "draft",
                            "tool_history": [{"tool": "grep", "result": "hit"}],
                        },
                    )
                ],
            )
        if main_calls == 2:
            return LLMResponse(
                content="revised",
                tool_calls=[
                    ToolCallRequest(
                        id="critic_2",
                        name="critic_check",
                        arguments={
                            "task": "task",
                            "draft": "revised",
                            "tool_history": [{"tool": "grep", "result": "hit"}],
                        },
                    )
                ],
            )
        return LLMResponse(content="final answer")

    provider.chat_with_retry = chat_with_retry
    loop = TerraAgentLoop(
        bus=MessageBus(),
        provider=provider,
                model="test-model",
        runtime_config=config,
    )
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        final_content, _tools, _messages, stop_reason, _had_injections = await loop._run_agent_loop(
            [{"role": "user", "content": "task"}],
            session_key=ctx.session_key,
        )
    finally:
        reset_terraagent_context(token)

    assert stop_reason == "critic_max_rounds"
    assert ctx.critic_failed_at_max_rounds is True
    assert "maximum of 2 critic_check calls" in final_content
    assert "still unsupported" in final_content


def test_outbound_stop_reason_uses_public_contract(tmp_path: Path) -> None:
    config = _config(tmp_path)
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = GenerationSettings()
    loop = TerraAgentLoop(
        bus=MessageBus(),
        provider=provider,
                model="test-model",
        runtime_config=config,
    )

    outbound = loop._assemble_outbound(
        InboundMessage(channel="websocket", sender_id="u", chat_id="c", content="hi"),
        "question?",
        "ask_user",
        False,
        None,
    )

    assert outbound is not None
    assert outbound.metadata["stop_reason"] == "ask_user_interrupt"


def test_api_response_helpers_include_public_stop_reason() -> None:
    from terraagent.api.server import _chat_completion_response, _sse_chunk

    response = _chat_completion_response("done", "test-model", stop_reason="ask_user")
    assert response["stop_reason"] == "ask_user_interrupt"
    assert response["choices"][0]["stop_reason"] == "ask_user_interrupt"

    chunk = _sse_chunk(
        "",
        "test-model",
        "chunk-1",
        finish_reason="stop",
        stop_reason="critic_max_rounds",
    )
    payload = json.loads(chunk.decode().removeprefix("data: ").strip())
    assert payload["stop_reason"] == "critic_max_rounds"
    assert payload["choices"][0]["stop_reason"] == "critic_max_rounds"

    default_response = _chat_completion_response("done", "test-model")
    assert default_response["stop_reason"] == "completed"


@pytest.mark.asyncio
async def test_websocket_message_and_turn_end_include_stop_reason() -> None:
    class FakeConnection:
        def __init__(self) -> None:
            self.frames: list[str] = []

        async def send(self, raw: str) -> None:
            self.frames.append(raw)

    channel = WebSocketChannel(WebSocketConfig(), MessageBus())
    channel._try_append_webui_transcript = lambda *_args, **_kwargs: None
    conn = FakeConnection()
    channel._attach(conn, "chat-1")
    await channel.send_turn_end("chat-1", stop_reason="critic_max_rounds")
    await channel.send(
        OutboundMessage(
            channel="websocket",
            chat_id="chat-1",
            content="done",
            metadata={"stop_reason": "critic_max_rounds"},
        )
    )

    turn_end = json.loads(conn.frames[0])
    message = json.loads(conn.frames[1])
    assert turn_end["stop_reason"] == "critic_max_rounds"
    assert message["stop_reason"] == "critic_max_rounds"
