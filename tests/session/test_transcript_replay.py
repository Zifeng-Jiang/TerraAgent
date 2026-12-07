"""Tests for pure WebUI transcript replay."""

from __future__ import annotations

from terraagent.session.replay import replay_transcript_to_ui_messages


def test_replay_delta_and_turn_end() -> None:
    lines = [
        {"event": "user", "chat_id": "t2", "text": "q"},
        {"event": "reasoning_delta", "chat_id": "t2", "text": "think"},
        {"event": "reasoning_end", "chat_id": "t2"},
        {"event": "delta", "chat_id": "t2", "text": "a"},
        {"event": "stream_end", "chat_id": "t2"},
        {"event": "turn_end", "chat_id": "t2", "latency_ms": 42},
    ]
    msgs = replay_transcript_to_ui_messages(lines)
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == "q"
    assert msgs[1]["role"] == "assistant"
    assert msgs[1]["content"] == "a"
    assert msgs[1]["reasoning"] == "think"
    assert msgs[1]["latencyMs"] == 42


def test_replay_hydrates_assistant_text_and_stable_media_refs() -> None:
    lines = [
        {
            "event": "delta",
            "chat_id": "t-media",
            "text": "![map](assets/map.png)",
        },
        {"event": "stream_end", "chat_id": "t-media"},
        {
            "event": "message",
            "chat_id": "t-media",
            "text": "attachment",
            "media_refs": [
                {
                    "scope": "session",
                    "path": "assets/result.png",
                    "name": "result.png",
                }
            ],
        },
    ]

    msgs = replay_transcript_to_ui_messages(
        lines,
        rewrite_assistant_text=lambda text: text.replace("assets/map.png", "/api/media/fresh/map"),
        augment_assistant_media=lambda rec: (
            [
                {
                    "kind": "image",
                    "url": "/api/media/fresh/result",
                    "name": "result.png",
                }
            ]
            if rec.get("media_refs")
            else []
        ),
    )

    assert msgs[0]["content"] == "![map](/api/media/fresh/map)"
    assert msgs[1]["media"] == [
        {
            "kind": "image",
            "url": "/api/media/fresh/result",
            "name": "result.png",
        }
    ]


def test_replay_file_edit_event_creates_file_activity() -> None:
    lines = [
        {"event": "user", "chat_id": "t-file", "text": "edit"},
        {
            "event": "message",
            "chat_id": "t-file",
            "text": 'write_file({"path":"foo.txt"})',
            "kind": "tool_hint",
        },
        {
            "event": "file_edit",
            "chat_id": "t-file",
            "edits": [
                {
                    "version": 1,
                    "call_id": "call-write",
                    "tool": "write_file",
                    "path": "foo.txt",
                    "phase": "end",
                    "added": 2,
                    "deleted": 1,
                    "approximate": False,
                    "status": "done",
                },
            ],
        },
    ]

    msgs = replay_transcript_to_ui_messages(lines)

    assert len(msgs) == 3
    assert msgs[1]["kind"] == "trace"
    assert msgs[1]["traces"] == ['write_file({"path":"foo.txt"})']
    assert "fileEdits" not in msgs[1]
    assert msgs[2]["kind"] == "trace"
    assert msgs[2]["traces"] == []
    assert msgs[2]["fileEdits"] == [
        {
            "version": 1,
            "call_id": "call-write",
            "tool": "write_file",
            "path": "foo.txt",
            "phase": "end",
            "added": 2,
            "deleted": 1,
            "approximate": False,
            "status": "done",
        },
    ]
    assert msgs[2]["activitySegmentId"]
    assert msgs[2]["activitySegmentId"] != msgs[1]["activitySegmentId"]
