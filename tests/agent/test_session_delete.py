"""Tests for TerraAgentSessionManager.delete_session and read_session_file."""

from pathlib import Path

import pytest

from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    require_terraagent_context,
    reset_terraagent_context,
)
from terraagent.runtime.user_workspace import external_id_path_component
from terraagent.session.manager import Session, TerraAgentSessionManager


@pytest.fixture
def runtime_config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(data_root=str(tmp_path / "data"), sandbox_runner_mode="local")


@pytest.fixture(autouse=True)
def bound_context(runtime_config: RuntimeConfig):
    context = TerraAgentRunContext.from_config(
        runtime_config,
        sender_id="user-1",
        chat_id="abc",
        session_key="telegram:abc",
    )
    token = bind_terraagent_context(context)
    try:
        yield context
    finally:
        reset_terraagent_context(token)


@pytest.fixture
def manager(runtime_config: RuntimeConfig) -> TerraAgentSessionManager:
    return TerraAgentSessionManager(runtime_config)


def _seed(sm: TerraAgentSessionManager, key: str = "telegram:abc") -> TerraAgentSessionManager:
    session = Session(key=key)
    session.add_message("user", "hello")
    session.add_message("assistant", "hi back")
    sm.save(session)
    return sm


def test_delete_session_removes_file_and_invalidates_cache(
    manager: TerraAgentSessionManager,
) -> None:
    sm = _seed(manager, "telegram:abc")
    sandbox_path = sm._get_session_sandbox_path("telegram:abc")
    assert sm._runner.internal_read_text(sandbox_path, require_terraagent_context()) is not None
    # Populate cache as a real consumer would.
    cached = sm.get_or_create("telegram:abc")
    assert cached.messages

    assert sm.delete_session("telegram:abc") is True
    assert sm._runner.internal_read_text(sandbox_path, require_terraagent_context()) is None
    # Subsequent get_or_create returns a fresh, empty Session (no stale cache).
    fresh = sm.get_or_create("telegram:abc")
    assert fresh.messages == []


def test_delete_session_returns_false_when_missing(manager: TerraAgentSessionManager) -> None:
    assert manager.delete_session("nope:none") is False


def test_read_session_file_returns_metadata_and_messages(
    manager: TerraAgentSessionManager,
) -> None:
    sm = _seed(manager, "telegram:abc")
    data = sm.read_session_file("telegram:abc")
    assert data is not None
    assert data["key"] == "telegram:abc"
    assert isinstance(data["messages"], list)
    assert [m["role"] for m in data["messages"]] == ["user", "assistant"]
    assert data["created_at"]
    assert data["updated_at"]


def test_read_session_file_does_not_populate_cache(manager: TerraAgentSessionManager) -> None:
    sm = _seed(manager, "telegram:abc")
    sm.invalidate("telegram:abc")
    assert "user-1:telegram:abc" not in sm._cache
    sm.read_session_file("telegram:abc")
    assert "user-1:telegram:abc" not in sm._cache


def test_read_session_file_missing(manager: TerraAgentSessionManager) -> None:
    assert manager.read_session_file("nope:none") is None


def test_unsafe_session_key_is_encoded_into_typed_session_path(
    manager: TerraAgentSessionManager,
) -> None:
    component = external_id_path_component("abc/def", label="chat_id")
    assert manager._get_session_sandbox_path("telegram:abc/def") == (
        f"/workspace/sessions/{component}/history/agent.jsonl"
    )
