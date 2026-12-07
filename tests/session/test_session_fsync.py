"""Tests for session fsync and flush_all on graceful shutdown."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.session.manager import TerraAgentSessionManager

_IS_WINDOWS = sys.platform == "win32"


@pytest.fixture
def runtime_config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(data_root=str(tmp_path), sandbox_runner_mode="local")


@pytest.fixture(autouse=True)
def bound_context(runtime_config: RuntimeConfig):
    context = TerraAgentRunContext.from_config(
        runtime_config,
        sender_id="user-1",
        chat_id="chat-1",
        session_key="test:chat-1",
    )
    token = bind_terraagent_context(context)
    try:
        yield context
    finally:
        reset_terraagent_context(token)


@pytest.fixture
def manager(runtime_config: RuntimeConfig) -> TerraAgentSessionManager:
    return TerraAgentSessionManager(runtime_config)


class TestSaveFsync:
    """Verify that save(fsync=True) calls os.fsync."""

    def test_save_without_fsync_does_not_call_fsync(self, manager: TerraAgentSessionManager):
        session = manager.get_or_create("test:no-fsync")
        session.add_message("user", "hello")

        with patch("os.fsync") as mock_fsync:
            manager.save(session, fsync=False)
            mock_fsync.assert_not_called()

    def test_save_with_fsync_calls_fsync(self, manager: TerraAgentSessionManager):
        session = manager.get_or_create("test:with-fsync")
        session.add_message("user", "hello")

        with patch("os.fsync") as mock_fsync:
            manager.save(session, fsync=True)
            # File fsync always runs; directory fsync only on non-Windows.
            expected = 1 if _IS_WINDOWS else 2
            assert mock_fsync.call_count == expected

    def test_save_default_no_fsync(self, manager: TerraAgentSessionManager):
        """Default save() should not fsync (backward compat)."""
        session = manager.get_or_create("test:default")
        session.add_message("user", "hello")

        with patch("os.fsync") as mock_fsync:
            manager.save(session)
            mock_fsync.assert_not_called()


class TestFlushAll:
    """Verify flush_all re-saves all cached sessions with fsync."""

    def test_flush_all_empty_cache(self, manager: TerraAgentSessionManager):
        assert manager.flush_all() == 0

    def test_flush_all_saves_cached_sessions(self, manager: TerraAgentSessionManager):
        s1 = manager.get_or_create("test:session-1")
        s1.add_message("user", "msg 1")
        manager.save(s1)

        s2 = manager.get_or_create("test:session-2")
        s2.add_message("user", "msg 2")
        manager.save(s2)

        flushed = manager.flush_all()
        assert flushed == 2

    def test_flush_all_uses_fsync(self, manager: TerraAgentSessionManager):
        session = manager.get_or_create("test:fsync-check")
        session.add_message("user", "important")
        manager.save(session)

        with patch("os.fsync") as mock_fsync:
            manager.flush_all()
            # file fsync always; directory fsync only on non-Windows
            expected = 1 if _IS_WINDOWS else 2
            assert mock_fsync.call_count == expected

    def test_flush_all_continues_on_error(self, manager: TerraAgentSessionManager):
        """One broken session should not prevent others from flushing."""
        s1 = manager.get_or_create("test:good")
        s1.add_message("user", "ok")
        manager.save(s1)

        s2 = manager.get_or_create("test:bad")
        s2.add_message("user", "ok")
        manager.save(s2)

        original_save = manager.save
        call_count = {"n": 0}

        def patched_save(session, *, fsync=False):
            call_count["n"] += 1
            if session.key == "test:bad":
                raise OSError("disk on fire")
            original_save(session, fsync=fsync)

        manager.save = patched_save
        flushed = manager.flush_all()

        # One succeeded, one failed — flush_all returns successful count
        assert flushed == 1
        assert call_count["n"] == 2

    def test_flush_all_data_survives_reload(self, runtime_config: RuntimeConfig):
        """Data flushed by flush_all should survive a fresh TerraAgentSessionManager load."""
        mgr1 = TerraAgentSessionManager(runtime_config)
        session = mgr1.get_or_create("test:persist")
        session.add_message("user", "remember this")
        session.add_message("assistant", "noted")
        mgr1.save(session)
        mgr1.flush_all()

        # Simulate process restart — new manager, cold cache
        mgr2 = TerraAgentSessionManager(runtime_config)
        reloaded = mgr2.get_or_create("test:persist")
        history = reloaded.get_history(max_messages=100)

        assert len(history) == 2
        assert history[0]["content"] == "remember this"
        assert history[1]["content"] == "noted"
