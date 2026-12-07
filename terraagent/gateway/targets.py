"""Typed gateway access to recent runner-owned session targets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from terraagent.runtime.context import TerraAgentRunContext
from terraagent.sandbox.client import TerraAgentSandboxClient


@dataclass(frozen=True, slots=True)
class TerraAgentGatewayTarget:
    channel: str
    sender_id: str
    chat_id: str
    session_key: str


class TerraAgentGatewayTargetRepository:
    """Resolve proactive-delivery targets through a typed internal runner RPC."""

    def __init__(
        self,
        runtime_config: object,
        sandbox_client: TerraAgentSandboxClient | None = None,
    ) -> None:
        self._config = runtime_config
        self._runner = sandbox_client or TerraAgentSandboxClient(runtime_config)

    def recent(self, *, limit: int = 20) -> list[TerraAgentGatewayTarget]:
        context = TerraAgentRunContext.from_config(
            self._config,
            sender_id="gateway-system",
            chat_id="heartbeat",
            session_key="system:heartbeat",
        )
        rows = self._runner.internal_list_recent_session_targets(
            context,
            limit=limit,
        )
        targets: list[TerraAgentGatewayTarget] = []
        for row in rows:
            channel = row.get("channel", "").strip()
            sender_id = row.get("sender_id", "").strip()
            chat_id = row.get("chat_id", "").strip()
            session_key = row.get("session_key", "").strip()
            if channel and sender_id and chat_id and session_key:
                targets.append(
                    TerraAgentGatewayTarget(
                        channel=channel,
                        sender_id=sender_id,
                        chat_id=chat_id,
                        session_key=session_key,
                    )
                )
        return targets

    def first_enabled(
        self,
        enabled_channels: Iterable[str],
    ) -> TerraAgentGatewayTarget | None:
        enabled = set(enabled_channels)
        return next(
            (target for target in self.recent() if target.channel in enabled),
            None,
        )
