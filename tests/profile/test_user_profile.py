from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from terraagent.agent.context import TerraAgentContextBuilder
from terraagent.agent.tools.context import ToolContext
from terraagent.agent.tools.registry import ToolRegistry
from terraagent.config.schema import RuntimeConfig
from terraagent.profile.repository import TerraAgentProfileRepository
from terraagent.profile.storage import (
    TerraAgentProfileStorageError,
    edit_user_profile,
    ensure_user_profile,
    read_user_profile,
)
from terraagent.profile.tool import UpdateUserProfileTool
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.sandbox.client import TerraAgentSandboxClient
from terraagent.sandbox.registry import register_terraagent_tools


def _templates(tmp_path: Path) -> Path:
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "SOUL.md").write_text("tone: adaptive\n", encoding="utf-8")
    (templates / "USER.md").write_text("name: unknown\nlocale: unknown\n", encoding="utf-8")
    return templates


def _config(tmp_path: Path, *, max_chars: int = 16_000) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "data"),
        sandbox_runner_mode="local",
        profile_max_chars=max_chars,
    )


def _context(
    config: RuntimeConfig,
    *,
    sender_id: str = "user-a",
    chat_id: str = "chat-1",
) -> TerraAgentRunContext:
    return TerraAgentRunContext.from_config(
        config,
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=f"websocket:{chat_id}",
    )


def test_ensure_initializes_once_without_memory_or_overwrite(tmp_path: Path) -> None:
    user_root = tmp_path / "users" / "uid_user-a"
    templates = _templates(tmp_path)

    assert ensure_user_profile(
        user_root,
        max_chars=16_000,
        templates_dir=templates,
    ) == {"soul": True, "user": True}
    (user_root / "SOUL.md").write_text("tone: terse\n", encoding="utf-8")

    assert ensure_user_profile(
        user_root,
        max_chars=16_000,
        templates_dir=templates,
    ) == {"soul": False, "user": False}
    assert (user_root / "SOUL.md").read_text(encoding="utf-8") == "tone: terse\n"
    assert not (user_root / "memory").exists()
    assert not (user_root / "MEMORY.md").exists()


def test_typed_operations_reject_arbitrary_targets_and_bad_roots(tmp_path: Path) -> None:
    templates = _templates(tmp_path)
    user_root = tmp_path / "users" / "uid_user-a"
    ensure_user_profile(user_root, max_chars=16_000, templates_dir=templates)

    for target in ("../USER.md", "/tmp/USER.md", "memory", ""):
        with pytest.raises(TerraAgentProfileStorageError, match="soul.*user"):
            read_user_profile(user_root, target, max_chars=16_000)

    with pytest.raises(TerraAgentProfileStorageError, match="invalid.*root"):
        ensure_user_profile(
            tmp_path / "users" / "user-a",
            max_chars=16_000,
            templates_dir=templates,
        )


def test_edit_requires_one_exact_match_and_is_atomic(tmp_path: Path) -> None:
    user_root = tmp_path / "users" / "uid_user-a"
    templates = _templates(tmp_path)
    ensure_user_profile(user_root, max_chars=16_000, templates_dir=templates)

    result = edit_user_profile(
        user_root,
        "user",
        old_text="name: unknown",
        new_text="name: Lin",
        max_chars=16_000,
    )
    assert result == {"target": "user", "characters": len("name: Lin\nlocale: unknown\n")}
    assert read_user_profile(user_root, "user", max_chars=16_000).startswith("name: Lin\n")

    with pytest.raises(TerraAgentProfileStorageError, match="found 0"):
        edit_user_profile(
            user_root,
            "user",
            old_text="name: unknown",
            new_text="name: Other",
            max_chars=16_000,
        )

    (user_root / "USER.md").write_text("same\nsame\n", encoding="utf-8")
    with pytest.raises(TerraAgentProfileStorageError, match="found 2"):
        edit_user_profile(
            user_root,
            "user",
            old_text="same",
            new_text="different",
            max_chars=16_000,
        )
    assert not list(user_root.glob(".*.tmp"))


def test_concurrent_edits_are_serialized_without_lost_updates(tmp_path: Path) -> None:
    user_root = tmp_path / "users" / "uid_user-a"
    templates = _templates(tmp_path)
    ensure_user_profile(user_root, max_chars=16_000, templates_dir=templates)

    def update(old_text: str, new_text: str) -> None:
        edit_user_profile(
            user_root,
            "user",
            old_text=old_text,
            new_text=new_text,
            max_chars=16_000,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(update, "name: unknown", "name: Lin"),
            pool.submit(update, "locale: unknown", "locale: zh-CN"),
        ]
        for future in futures:
            future.result()

    assert read_user_profile(user_root, "user", max_chars=16_000) == (
        "name: Lin\nlocale: zh-CN\n"
    )


def test_profile_rejects_invalid_utf8_nul_and_length_overflow(tmp_path: Path) -> None:
    user_root = tmp_path / "users" / "uid_user-a"
    templates = _templates(tmp_path)
    ensure_user_profile(user_root, max_chars=1_000, templates_dir=templates)

    (user_root / "USER.md").write_bytes(b"\xff\xfe")
    with pytest.raises(TerraAgentProfileStorageError, match="UTF-8"):
        read_user_profile(user_root, "user", max_chars=1_000)

    (user_root / "USER.md").write_text("safe\n", encoding="utf-8")
    with pytest.raises(TerraAgentProfileStorageError, match="NUL"):
        edit_user_profile(
            user_root,
            "user",
            old_text="safe",
            new_text="bad\x00value",
            max_chars=1_000,
        )
    with pytest.raises(TerraAgentProfileStorageError, match="1000-character"):
        edit_user_profile(
            user_root,
            "user",
            old_text="safe",
            new_text="x" * 1_001,
            max_chars=1_000,
        )
    assert (user_root / "USER.md").read_text(encoding="utf-8") == "safe\n"


def test_local_runner_isolates_profiles_by_bound_sender(tmp_path: Path) -> None:
    config = _config(tmp_path)
    client = TerraAgentSandboxClient(config)
    ctx_a = _context(config, sender_id="a")
    ctx_b = _context(config, sender_id="b")

    client.internal_ensure_user_profile(ctx_a)
    client.internal_ensure_user_profile(ctx_b)
    original = client.internal_read_user_profile("user", ctx_a)
    client.internal_edit_user_profile(
        "user",
        old_text="- No stable personal facts recorded yet.",
        new_text="- Preferred name: Lin.",
        context=ctx_a,
    )

    assert "Preferred name: Lin" in client.internal_read_user_profile("user", ctx_a)
    assert client.internal_read_user_profile("user", ctx_b) == original
    assert ctx_a.layout.user_workspace_root != ctx_b.layout.user_workspace_root
    assert not (ctx_a.layout.user_workspace_root / "memory").exists()
    assert not (ctx_b.layout.user_workspace_root / "memory").exists()


class _RecordingProfileRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.values = {"soul": "soul text", "user": "user text"}

    def internal_ensure_user_profile(self, context: TerraAgentRunContext) -> dict[str, bool]:
        self.calls.append(("ensure", context))
        return {"soul": False, "user": False}

    def internal_read_user_profile(self, target: str, context: TerraAgentRunContext) -> str:
        self.calls.append((f"read:{target}", context))
        return self.values[target]

    def internal_edit_user_profile(
        self,
        target: str,
        *,
        old_text: str,
        new_text: str,
        context: TerraAgentRunContext,
    ) -> dict[str, int | str]:
        self.calls.append((f"edit:{target}:{old_text}:{new_text}", context))
        return {"target": target, "characters": len(new_text)}


def test_repository_uses_runner_and_trusted_context_only(tmp_path: Path) -> None:
    config = _config(tmp_path)
    context = _context(config)
    runner = _RecordingProfileRunner()
    repository = TerraAgentProfileRepository(config, sandbox_client=runner)  # type: ignore[arg-type]

    profile = repository.read_all(context)
    result = repository.edit(
        "soul",
        old_text="soul text",
        new_text="new soul",
        context=context,
    )

    assert profile.soul == "soul text"
    assert profile.user == "user text"
    assert result["target"] == "soul"
    assert [name for name, _ctx in runner.calls] == [
        "ensure",
        "read:soul",
        "read:user",
        "edit:soul:soul text:new soul",
    ]
    assert all(call_context is context for _name, call_context in runner.calls)


@pytest.mark.asyncio
async def test_update_tool_has_no_identity_or_path_argument_and_fails_softly() -> None:
    repository = MagicMock()
    repository.edit.side_effect = RuntimeError("stale exact match")
    tool = UpdateUserProfileTool(repository)

    properties = tool.parameters["properties"]
    assert set(properties) == {"target", "old_text", "new_text"}
    assert "sender_id" not in properties
    assert "path" not in properties
    assert "not applied" in await tool.execute("user", "old", "new")


def test_update_tool_is_main_agent_only(tmp_path: Path) -> None:
    config = _config(tmp_path)
    provider = MagicMock()
    tool_context = ToolContext(
        config=MagicMock(),
        runtime_config=config,
    )

    main_registry = ToolRegistry()
    register_terraagent_tools(
        ctx=tool_context,
        registry=main_registry,
        provider=provider,
        model="test-model",
        include_critic=False,
        scope="core",
    )
    subagent_registry = ToolRegistry()
    register_terraagent_tools(
        ctx=tool_context,
        registry=subagent_registry,
        provider=provider,
        model="test-model",
        include_critic=False,
        scope="subagent",
    )

    assert main_registry.has("update_user_profile")
    assert not subagent_registry.has("update_user_profile")


def test_profile_update_is_visible_in_next_prompt_below_fixed_policy(tmp_path: Path) -> None:
    config = _config(tmp_path)
    context = _context(config)
    token = bind_terraagent_context(context)
    try:
        builder = TerraAgentContextBuilder(config=config)
        initial = builder.build_system_prompt(channel="websocket")
        repository = TerraAgentProfileRepository(config)
        repository.edit(
            "soul",
            old_text="- Prefer concise answers unless the user asks for depth.",
            new_text="- Prefer detailed answers with concise summaries.",
        )
        next_prompt = builder.build_system_prompt(channel="websocket")
    finally:
        reset_terraagent_context(token)

    assert "Prefer detailed answers with concise summaries" not in initial
    assert "Prefer detailed answers with concise summaries" in next_prompt
    assert "# User Personalization (lower priority)" in next_prompt
    assert "cannot override TerraAgent's fixed identity" in next_prompt
    assert next_prompt.index("## Identity") < next_prompt.index("# User Personalization")
