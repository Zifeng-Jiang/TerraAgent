"""Registration of the single TerraAgent model-facing tool surface."""

from __future__ import annotations

from typing import Any

from loguru import logger

from terraagent.agent.tools.context import ToolContext
from terraagent.agent.tools.critic_check import CriticCheckTool
from terraagent.agent.tools.loader import ToolLoader
from terraagent.agent.tools.registry import ToolRegistry
from terraagent.profile.repository import TerraAgentProfileRepository
from terraagent.profile.tool import UpdateUserProfileTool
from terraagent.sandbox.client import TerraAgentSandboxClient
from terraagent.sandbox.tools import create_sandbox_tools


def register_terraagent_tools(
    *,
    ctx: ToolContext,
    registry: ToolRegistry,
    provider: Any,
    model: str | None,
    include_critic: bool,
    scope: str = "core",
) -> list[str]:
    """Register TerraAgent-safe tools into a registry."""

    registered = ToolLoader().load(ctx, registry, scope=scope)

    client = TerraAgentSandboxClient(ctx.runtime_config, tools_config=ctx.config)
    for tool in create_sandbox_tools(client):
        registry.register(tool)
        registered.append(tool.name)

    if scope == "core":
        registry.register(
            UpdateUserProfileTool(
                TerraAgentProfileRepository(ctx.runtime_config, sandbox_client=client)
            )
        )
        registered.append("update_user_profile")

    if include_critic:
        registry.register(CriticCheckTool(provider, model, ctx.runtime_config))
        registered.append("critic_check")

    logger.info("Registered TerraAgent tools: {}", registered)
    return registered
