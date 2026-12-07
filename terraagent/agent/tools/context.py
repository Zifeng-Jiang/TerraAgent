"""Runtime context for tool construction."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable


@dataclass(frozen=True)
class RequestContext:
    """Per-request context injected into tools at message-processing time."""
    channel: str
    chat_id: str
    sender_id: str | None = None
    message_id: str | None = None
    session_key: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ContextAware(Protocol):
    def set_context(self, ctx: RequestContext) -> None:
        ...


@dataclass
class ToolContext:
    config: Any
    bus: Any | None = None
    subagent_manager: Any | None = None
    sessions: Any | None = None
    provider_snapshot_loader: Callable[[], Any] | None = None
    runtime_config: Any | None = None
