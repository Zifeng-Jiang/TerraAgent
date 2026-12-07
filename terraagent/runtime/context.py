"""Per-turn TerraAgent runtime context."""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from terraagent.runtime.user_workspace import TerraAgentPathLayout, resolve_terraagent_paths

_CURRENT_TERRAAGENT_CONTEXT: ContextVar["TerraAgentRunContext | None"] = ContextVar(
    "terraagent_run_context",
    default=None,
)


@dataclass(slots=True)
class TerraAgentRunContext:
    """TerraAgent request context shared by tools, sessions, and sub-agents."""

    sender_id: str
    chat_id: str
    session_key: str
    layout: TerraAgentPathLayout
    config: Any
    critic_check_calls: int = 0
    critic_max_rounds_reached: bool = False
    last_critic_passed: bool | None = None
    last_critic_feedback: str = ""
    critic_failed_at_max_rounds: bool = False

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        sender_id: str,
        chat_id: str,
        session_key: str,
        create_layout: bool = False,
    ) -> "TerraAgentRunContext":
        data_root = Path(getattr(config, "data_root", "/data2/public/TerraAgent"))
        public_raw = getattr(config, "public_datasets_root", "")
        public_root = Path(public_raw) if public_raw else None
        # Context binding must not create host paths from inside the agent container.
        # The sandbox-runner owns host layout creation because it has the data bind.
        layout = resolve_terraagent_paths(
            data_root=data_root,
            public_datasets_root=public_root,
            sender_id=sender_id,
            chat_id=chat_id,
            session_key=session_key,
            create=create_layout,
        )
        return cls(
            sender_id=layout.sender_id,
            chat_id=layout.chat_id,
            session_key=session_key,
            layout=layout,
            config=config,
        )


def current_terraagent_context() -> TerraAgentRunContext | None:
    return _CURRENT_TERRAAGENT_CONTEXT.get()


def require_terraagent_context() -> TerraAgentRunContext:
    ctx = current_terraagent_context()
    if ctx is None:
        raise RuntimeError("TerraAgentRunContext is not bound for this operation")
    return ctx


def bind_terraagent_context(ctx: TerraAgentRunContext) -> Token[TerraAgentRunContext | None]:
    return _CURRENT_TERRAAGENT_CONTEXT.set(ctx)


def reset_terraagent_context(token: Token[TerraAgentRunContext | None]) -> None:
    _CURRENT_TERRAAGENT_CONTEXT.reset(token)
