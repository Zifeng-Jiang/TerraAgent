"""One-shot worker executed inside a TerraAgent sandbox container."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from terraagent.runtime.context import TerraAgentRunContext
from terraagent.runtime.user_workspace import (
    TerraAgentPathError,
    TerraAgentPathLayout,
)
from terraagent.sandbox.client import _LocalSandboxBackend
from terraagent.sandbox.shell import SandboxExecPolicy

_WORKSPACE = Path("/workspace")
_PUBLIC_DATASETS = Path("/workspace/public/datasets")


def _context_from_payload(payload: dict[str, Any]) -> TerraAgentRunContext:
    sender_id = str(payload.get("sender_id") or "")
    chat_id = str(payload.get("chat_id") or "")
    sender_component = str(payload.get("sender_component") or sender_id)
    chat_component = str(payload.get("chat_component") or chat_id)
    session_key = str(payload.get("session_key") or f"websocket:{chat_id}")
    layout = TerraAgentPathLayout(
        data_root=_WORKSPACE,
        public_datasets_root=_PUBLIC_DATASETS,
        sender_id=sender_id,
        chat_id=chat_id,
        sender_component=sender_component,
        chat_component=chat_component,
        session_key=session_key,
        user_workspace_root=_WORKSPACE,
        session_root=_WORKSPACE / "sessions" / chat_component,
    )
    # sandbox-runner creates and owns the mounted layout before launching the
    # worker. The read-only worker must never try to create /workspace itself.
    config = SimpleNamespace(
        enforce_current_chat_id_only=bool(payload.get("enforce_current_chat_id_only", True)),
        exec_policy=SandboxExecPolicy.from_payload(payload.get("exec_policy")),
    )
    return TerraAgentRunContext(
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=session_key,
        layout=layout,
        config=config,
    )


async def _execute(payload: dict[str, Any]) -> Any:
    operation = str(payload.get("operation") or "")
    arguments = payload.get("arguments")
    if not isinstance(arguments, dict):
        raise TerraAgentPathError("arguments must be an object")
    context = _context_from_payload(payload)
    if payload.get("internal"):
        return _LocalSandboxBackend.run_internal(operation, arguments, context)
    return await _LocalSandboxBackend.run(operation, arguments, context)


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            raise TerraAgentPathError("request payload must be an object")
        result = asyncio.run(_execute(payload))
        response = {"ok": True, "result": result}
    except Exception as exc:
        response = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(response, ensure_ascii=False))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
