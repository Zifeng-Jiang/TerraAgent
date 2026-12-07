"""Application-facing repository for sandbox-runner managed user profiles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from terraagent.profile.storage import ProfileTarget, validate_profile_target
from terraagent.runtime.context import TerraAgentRunContext, require_terraagent_context
from terraagent.sandbox.client import TerraAgentSandboxClient


@dataclass(frozen=True, slots=True)
class TerraAgentUserProfile:
    soul: str
    user: str


class TerraAgentProfileRepository:
    """Read and edit the bound user's profile through sandbox-runner RPC only."""

    def __init__(
        self,
        config: Any,
        *,
        sandbox_client: TerraAgentSandboxClient | None = None,
    ) -> None:
        self.config = config
        self._sandbox = sandbox_client or TerraAgentSandboxClient(config)

    def ensure(self, context: TerraAgentRunContext | None = None) -> dict[str, bool]:
        return self._sandbox.internal_ensure_user_profile(context or require_terraagent_context())

    def read(
        self,
        target: ProfileTarget | str,
        context: TerraAgentRunContext | None = None,
    ) -> str:
        typed_target = validate_profile_target(target)
        ctx = context or require_terraagent_context()
        self.ensure(ctx)
        return self._sandbox.internal_read_user_profile(typed_target, ctx)

    def read_all(self, context: TerraAgentRunContext | None = None) -> TerraAgentUserProfile:
        ctx = context or require_terraagent_context()
        self.ensure(ctx)
        return TerraAgentUserProfile(
            soul=self._sandbox.internal_read_user_profile("soul", ctx),
            user=self._sandbox.internal_read_user_profile("user", ctx),
        )

    def edit(
        self,
        target: ProfileTarget | str,
        *,
        old_text: str,
        new_text: str,
        context: TerraAgentRunContext | None = None,
    ) -> dict[str, int | str]:
        typed_target = validate_profile_target(target)
        return self._sandbox.internal_edit_user_profile(
            typed_target,
            old_text=old_text,
            new_text=new_text,
            context=context or require_terraagent_context(),
        )
