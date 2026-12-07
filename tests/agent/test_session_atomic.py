"""Tests for atomic session save and corrupt-file repair."""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    require_terraagent_context,
    reset_terraagent_context,
)
from terraagent.session.manager import Session, TerraAgentSessionManager


@pytest.fixture
def runtime_config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(data_root=str(tmp_path / "data"), sandbox_runner_mode="local")


@pytest.fixture(autouse=True)
def bound_context(runtime_config: RuntimeConfig):
    context = TerraAgentRunContext.from_config(
        runtime_config,
        sender_id="user-1",
        chat_id="1",
        session_key="test:1",
    )
    token = bind_terraagent_context(context)
    try:
        yield context
    finally:
        reset_terraagent_context(token)


@pytest.fixture
def manager(runtime_config: RuntimeConfig) -> TerraAgentSessionManager:
    return TerraAgentSessionManager(runtime_config)


def _write_session_text(manager: TerraAgentSessionManager, key: str, text: str) -> None:
    manager._runner.internal_write_text_atomic(
        manager._get_session_sandbox_path(key),
        text,
        require_terraagent_context(),
    )


def _read_session_text(manager: TerraAgentSessionManager, key: str) -> str:
    text = manager._runner.internal_read_text(
        manager._get_session_sandbox_path(key),
        require_terraagent_context(),
    )
    assert text is not None
    return text


class TestAtomicSave:
    def test_save_creates_valid_jsonl(self, manager: TerraAgentSessionManager):
        mgr = manager
        session = Session(key="test:1")
        session.add_message("user", "hello")
        session.add_message("assistant", "hi")

        mgr.save(session)

        lines = _read_session_text(mgr, "test:1").strip().split("\n")
        assert len(lines) == 3

        meta = json.loads(lines[0])
        assert meta["_type"] == "metadata"
        assert meta["key"] == "test:1"

        msg1 = json.loads(lines[1])
        assert msg1["role"] == "user"
        assert msg1["content"] == "hello"

    def test_no_tmp_file_left_after_successful_save(self, manager: TerraAgentSessionManager):
        mgr = manager
        session = Session(key="test:clean")
        mgr.save(session)

        tmp_files = mgr._runner.internal_glob_files(
            "/workspace/sessions/*/history/.*.tmp",
            require_terraagent_context(),
        )
        assert tmp_files == []

    def test_tmp_file_cleaned_up_on_write_failure(self, manager: TerraAgentSessionManager):
        mgr = manager
        session = Session(key="test:fail")
        session.messages = [
            {"role": "user", "content": "ok"},
            {"role": "assistant", "content": "will fail"},
        ]

        with patch(
            "terraagent.sandbox.internal_storage.os.replace",
            side_effect=OSError("simulated disk full"),
        ):
            with pytest.raises(OSError, match="simulated disk full"):
                mgr.save(session)

        tmp_files = mgr._runner.internal_glob_files(
            "/workspace/sessions/*/history/.*.tmp",
            require_terraagent_context(),
        )
        assert tmp_files == []

    def test_overwrite_preserves_latest_data(self, manager: TerraAgentSessionManager):
        mgr = manager
        session = Session(key="test:overwrite")

        session.add_message("user", "first")
        mgr.save(session)

        session.add_message("user", "second")
        mgr.save(session)

        mgr.invalidate("test:overwrite")
        loaded = mgr.get_or_create("test:overwrite")
        assert len(loaded.messages) == 2
        assert loaded.messages[0]["content"] == "first"
        assert loaded.messages[1]["content"] == "second"

    def test_consecutive_saves_are_consistent(self, manager: TerraAgentSessionManager):
        mgr = manager
        session = Session(key="test:consistency")

        for i in range(5):
            session.add_message("user", f"msg{i}")
            mgr.save(session)

        mgr.invalidate("test:consistency")
        loaded = mgr.get_or_create("test:consistency")
        assert len(loaded.messages) == 5
        for i in range(5):
            assert loaded.messages[i]["content"] == f"msg{i}"


class TestRepairCorruptFile:
    def _write_corrupt_jsonl(
        self,
        manager: TerraAgentSessionManager,
        key: str,
        lines: list[str],
    ) -> None:
        _write_session_text(manager, key, "\n".join(lines) + "\n")

    def test_truncated_last_line_recovered(self, manager: TerraAgentSessionManager):
        mgr = manager

        valid_meta = json.dumps({
            "_type": "metadata",
            "key": "test:trunc",
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "metadata": {},
            "last_consolidated": 0,
        })
        valid_msg = json.dumps({"role": "user", "content": "hello"})

        self._write_corrupt_jsonl(mgr, "test:trunc", [
            valid_meta,
            valid_msg,
            '{"role": "assistant", "content": "partial...',
        ])

        session = mgr._load("test:trunc")
        assert session is not None
        assert len(session.messages) == 1
        assert session.messages[0]["content"] == "hello"

    def test_corrupt_metadata_line_skipped(self, manager: TerraAgentSessionManager):
        mgr = manager

        self._write_corrupt_jsonl(mgr, "test:badmeta", [
            "NOT VALID JSON!!!",
            '{"role": "user", "content": "survived"}',
        ])

        session = mgr._load("test:badmeta")
        assert session is not None
        assert len(session.messages) == 1
        assert session.messages[0]["content"] == "survived"

    def test_all_corrupt_lines_returns_none(self, manager: TerraAgentSessionManager):
        mgr = manager

        self._write_corrupt_jsonl(mgr, "test:allbad", [
            "garbage line 1",
            "garbage line 2",
            "{{invalid json",
        ])

        session = mgr._load("test:allbad")
        assert session is None

    def test_empty_file_returns_empty_session(self, manager: TerraAgentSessionManager):
        mgr = manager
        _write_session_text(mgr, "test:empty", "")

        session = mgr._load("test:empty")
        assert session is not None
        assert session.messages == []
        assert session.key == "test:empty"

    def test_repair_preserves_valid_messages_amid_corruption(
        self,
        manager: TerraAgentSessionManager,
    ):
        mgr = manager

        self._write_corrupt_jsonl(mgr, "test:mixed", [
            json.dumps({"_type": "metadata", "key": "test:mixed",
                        "created_at": datetime.now().isoformat(),
                        "updated_at": datetime.now().isoformat(),
                        "metadata": {}, "last_consolidated": 0}),
            "BROKEN",
            json.dumps({"role": "user", "content": "msg1"}),
            '{"role": "assistant", "content": "broken',
            json.dumps({"role": "user", "content": "msg2"}),
        ])

        session = mgr._load("test:mixed")
        assert session is not None
        assert len(session.messages) == 2
        assert session.messages[0]["content"] == "msg1"
        assert session.messages[1]["content"] == "msg2"

    def test_repair_with_bad_timestamp_uses_fallback(self, manager: TerraAgentSessionManager):
        mgr = manager

        self._write_corrupt_jsonl(mgr, "test:badts", [
            json.dumps({"_type": "metadata", "key": "test:badts",
                        "created_at": "not-a-date",
                        "updated_at": "also-bad",
                        "metadata": {}, "last_consolidated": 5}),
            json.dumps({"role": "user", "content": "hi"}),
        ])

        session = mgr._load("test:badts")
        assert session is not None
        assert session.last_consolidated == 5
        assert isinstance(session.created_at, datetime)

    def test_read_session_file_repairs_corrupt_jsonl(self, manager: TerraAgentSessionManager):
        mgr = manager

        self._write_corrupt_jsonl(mgr, "test:read-repair", [
            json.dumps({
                "_type": "metadata",
                "key": "test:read-repair",
                "created_at": datetime.now().isoformat(),
                "updated_at": datetime.now().isoformat(),
                "metadata": {"source": "repair"},
                "last_consolidated": 0,
            }),
            json.dumps({"role": "user", "content": "survived"}),
            '{"role": "assistant", "content": "partial...',
        ])

        payload = mgr.read_session_file("test:read-repair")
        assert payload is not None
        assert payload["key"] == "test:read-repair"
        assert payload["metadata"] == {"source": "repair"}
        assert payload["messages"] == [{"role": "user", "content": "survived"}]

    def test_list_sessions_keeps_repaired_corrupt_file(self, manager: TerraAgentSessionManager):
        mgr = manager

        self._write_corrupt_jsonl(mgr, "test:list-repair", [
            "NOT VALID JSON",
            json.dumps({
                "_type": "metadata",
                "key": "test:list-repair",
                "created_at": datetime.now().isoformat(),
                "updated_at": datetime.now().isoformat(),
                "metadata": {},
                "last_consolidated": 0,
            }),
            json.dumps({"role": "user", "content": "hello"}),
        ])

        sessions = mgr.list_sessions()
        assert any(s["key"] == "test:list-repair" for s in sessions)

    def test_get_or_create_returns_new_session_for_corrupt_file(
        self,
        manager: TerraAgentSessionManager,
    ):
        mgr = manager

        self._write_corrupt_jsonl(mgr, "test:fallback", ["{{{{"])

        session = mgr.get_or_create("test:fallback")
        assert session is not None
        assert session.messages == []
        assert session.key == "test:fallback"
