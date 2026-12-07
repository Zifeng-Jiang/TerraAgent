"""Runner-side discovery of recent user-facing session targets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from terraagent.runtime.user_workspace import external_id_path_component

_ENCODED_ID_PREFIX = "taid_"


def list_recent_session_targets(
    data_root: Path,
    *,
    limit: int,
) -> list[dict[str, str]]:
    """Return validated target metadata from runner-owned session files.

    This function is intentionally runner-side. Agent/runtime code accesses it
    only through the typed internal RPC and never scans host user directories.
    """
    if limit < 1 or limit > 100:
        raise ValueError("recent session target limit must be between 1 and 100")
    users_root = Path(data_root).expanduser() / "users"
    if not users_root.is_dir():
        return []

    rows: list[tuple[float, dict[str, str]]] = []
    for path in users_root.glob("uid_*/sessions/*/history/agent.jsonl"):
        if not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                first_line = stream.readline(256 * 1024)
            metadata = json.loads(first_line)
            row = _validated_target(path, metadata)
            if row is not None:
                rows.append((path.stat().st_mtime, row))
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError, TypeError):
            continue
    rows.sort(key=lambda item: item[0], reverse=True)
    return [row for _mtime, row in rows[:limit]]


def _validated_target(path: Path, metadata: Any) -> dict[str, str] | None:
    if not isinstance(metadata, dict) or metadata.get("_type") != "metadata":
        return None
    key = str(metadata.get("key") or "").strip()
    if ":" not in key:
        return None
    channel = key.split(":", 1)[0].strip()
    if not channel or channel in {"cli", "system", "heartbeat"}:
        return None

    sender_component = path.parents[3].name.removeprefix("uid_")
    chat_component = path.parents[1].name
    sender_id = str(metadata.get("sender_id") or "").strip()
    chat_id = str(metadata.get("chat_id") or "").strip()

    # Older safe-ID sessions can be recovered from their directory names.
    # Hashed legacy identifiers are intentionally skipped until the next save
    # records their raw trusted IDs in metadata.
    if not sender_id and not sender_component.startswith(_ENCODED_ID_PREFIX):
        sender_id = sender_component
    if not chat_id:
        key_chat_id = key.split(":", 1)[1]
        if external_id_path_component(key_chat_id, label="chat_id") == chat_component:
            chat_id = key_chat_id
    if not sender_id or not chat_id:
        return None
    if external_id_path_component(sender_id, label="sender_id") != sender_component:
        return None
    if external_id_path_component(chat_id, label="chat_id") != chat_component:
        return None

    return {
        "channel": channel,
        "sender_id": sender_id,
        "chat_id": chat_id,
        "session_key": key,
        "updated_at": str(metadata.get("updated_at") or ""),
    }
