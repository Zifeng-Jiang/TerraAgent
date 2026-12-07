"""Tests for TerraAgent session media hydration into LLM context."""

from __future__ import annotations

from pathlib import Path

import pytest

from terraagent.agent.context import (
    TerraAgentContextBuilder,
    assemble_user_content_with_media,
    load_session_image_blocks,
)
from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import bind_terraagent_context, reset_terraagent_context
from terraagent.sandbox.client import TerraAgentSandboxClient
from terraagent.session.manager import TerraAgentSession

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
        bundled_skills=["summarize"],
    )


def _ctx(config: RuntimeConfig, chat_id: str = "chat-1"):
    from terraagent.runtime.context import TerraAgentRunContext

    return TerraAgentRunContext.from_config(
        config,
        sender_id="abc123",
        chat_id=chat_id,
        session_key=f"websocket:{chat_id}",
    )


def _patch_runner_read(monkeypatch: pytest.MonkeyPatch, *, body: bytes | None = PNG_BYTES) -> None:
    def fake_read_bytes(self, sandbox_path: str, context) -> bytes | None:
        _ = self, context
        if sandbox_path.endswith(".png"):
            return body
        return None

    monkeypatch.setattr(TerraAgentSandboxClient, "internal_read_bytes", fake_read_bytes)


def test_build_messages_embeds_image_via_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    _patch_runner_read(monkeypatch)
    try:
        builder = TerraAgentContextBuilder(config=config)
        messages = builder.build_messages([], "describe this", media=["data/test.png"])
    finally:
        reset_terraagent_context(token)

    user_content = messages[-1]["content"]
    assert isinstance(user_content, list)
    assert any(block.get("type") == "image_url" for block in user_content)
    text_blocks = [block for block in user_content if block.get("type") == "text"]
    assert any("describe this" in block.get("text", "") for block in text_blocks)


def test_build_messages_accepts_sandbox_absolute_media_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    _patch_runner_read(monkeypatch)
    try:
        builder = TerraAgentContextBuilder(config=config)
        abs_ref = f"{ctx.layout.sandbox_session_root}/assets/out.png"
        messages = builder.build_messages([], "look", media=[abs_ref])
    finally:
        reset_terraagent_context(token)

    user_content = messages[-1]["content"]
    assert isinstance(user_content, list)
    image_blocks = [block for block in user_content if block.get("type") == "image_url"]
    assert image_blocks
    assert image_blocks[0]["_meta"]["path"] == "assets/out.png"


def test_session_get_history_hydrates_media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    session = TerraAgentSession(key="websocket:chat-1")
    session.add_message("user", "看图", media=["data/test.png"])
    token = bind_terraagent_context(ctx)
    _patch_runner_read(monkeypatch)
    try:
        history = session.get_history()
    finally:
        reset_terraagent_context(token)

    assert len(history) == 1
    content = history[0]["content"]
    assert isinstance(content, list)
    assert any(block.get("type") == "image_url" for block in content)


def test_load_session_image_blocks_warns_and_returns_empty_on_read_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    _patch_runner_read(monkeypatch, body=None)
    try:
        blocks = load_session_image_blocks(ctx, ["data/missing.png"])
    finally:
        reset_terraagent_context(token)

    assert blocks == []
    assert assemble_user_content_with_media("hello", blocks) == "hello"


def test_build_user_content_skips_media_without_context(tmp_path: Path) -> None:
    config = _config(tmp_path)
    builder = TerraAgentContextBuilder(config=config)
    content = builder._build_user_content("hello", ["data/test.png"])
    assert content == "hello"


def test_build_user_content_ignores_non_vision_media(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)

    def fake_read_bytes(self, sandbox_path: str, context) -> bytes | None:
        _ = self, context
        if sandbox_path.endswith(".png"):
            return PNG_BYTES
        if sandbox_path.endswith(".tif"):
            return b"II*\x00" + b"\x00" * 12
        return None

    monkeypatch.setattr(TerraAgentSandboxClient, "internal_read_bytes", fake_read_bytes)
    try:
        builder = TerraAgentContextBuilder(config=config)
        content = builder._build_user_content(
            "look",
            ["data/photo.png", "data/dem.tif"],
        )
    finally:
        reset_terraagent_context(token)

    assert isinstance(content, list)
    image_blocks = [block for block in content if block.get("type") == "image_url"]
    assert len(image_blocks) == 1
    assert image_blocks[0]["_meta"]["path"] == "data/photo.png"
