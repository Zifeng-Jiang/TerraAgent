from __future__ import annotations

from pathlib import Path

from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import TerraAgentRunContext
from terraagent.sandbox.client import TerraAgentSandboxClient
from terraagent.utils.file_edit_events import (
    build_file_edit_end_event,
    build_file_edit_start_event,
    line_diff_stats,
    prepare_file_edit_tracker,
    read_file_snapshot,
)


def _runtime(tmp_path: Path) -> tuple[TerraAgentRunContext, TerraAgentSandboxClient]:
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
    return context, TerraAgentSandboxClient(config)


def test_line_diff_stats_counts_replacements_insertions_and_deletions() -> None:
    assert line_diff_stats("a\nb\nc\n", "a\nB\nc\nd\n") == (2, 1)


def test_line_diff_stats_normalizes_crlf() -> None:
    assert line_diff_stats("a\r\nb\r\n", "a\nb\nc\n") == (1, 0)


def test_write_file_progress_snapshots_are_runner_backed(tmp_path: Path) -> None:
    context, runner = _runtime(tmp_path)
    target = context.layout.session_root / "work" / "notes.txt"
    target.write_text("old\nkeep\n", encoding="utf-8")
    params = {"path": "work/notes.txt", "content": "new\nkeep\nextra\n"}

    tracker = prepare_file_edit_tracker(
        call_id="call-write",
        tool_name="write_file",
        params=params,
        runner=runner,
        context=context,
    )
    assert tracker is not None
    assert tracker.path == "/workspace/sessions/chat-1/work/notes.txt"
    assert build_file_edit_start_event(tracker, params) == {
        "version": 1,
        "call_id": "call-write",
        "tool": "write_file",
        "path": "work/notes.txt",
        "phase": "start",
        "added": 2,
        "deleted": 1,
        "approximate": True,
        "status": "editing",
    }

    target.write_text("new\nkeep\nextra\n", encoding="utf-8")
    end = build_file_edit_end_event(tracker)
    assert end["phase"] == "end"
    assert end["status"] == "done"
    assert end["approximate"] is False
    assert (end["added"], end["deleted"]) == (2, 1)


def test_binary_file_is_reported_but_not_counted(tmp_path: Path) -> None:
    context, runner = _runtime(tmp_path)
    target = context.layout.session_root / "work" / "data.bin"
    target.write_bytes(b"\x00\x01before")
    tracker = prepare_file_edit_tracker(
        call_id="call-bin",
        tool_name="edit_file",
        params={"path": "work/data.bin", "old_string": "before", "new_string": "after"},
        runner=runner,
        context=context,
    )

    assert tracker is not None
    assert not read_file_snapshot(
        tracker.path,
        runner=runner,
        context=context,
    ).countable
    target.write_bytes(b"\x00\x01after")
    event = build_file_edit_end_event(tracker)
    assert event["binary"] is True
    assert (event["added"], event["deleted"]) == (0, 0)


def test_cross_chat_and_untracked_paths_do_not_create_trackers(tmp_path: Path) -> None:
    context, runner = _runtime(tmp_path)
    assert prepare_file_edit_tracker(
        call_id="call-other",
        tool_name="write_file",
        params={"path": "/workspace/sessions/other/work/x.txt", "content": "x"},
        runner=runner,
        context=context,
    ) is None
    assert prepare_file_edit_tracker(
        call_id="call-exec",
        tool_name="exec_shell",
        params={"path": "work/created-by-shell.txt"},
        runner=runner,
        context=context,
    ) is None
