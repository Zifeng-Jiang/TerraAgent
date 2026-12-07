"""Restricted main-agent tool for explicit, stable profile updates."""

from __future__ import annotations

from typing import Any

from terraagent.agent.tools.base import Tool
from terraagent.profile.repository import TerraAgentProfileRepository


class UpdateUserProfileTool(Tool):
    """Apply one minimal exact replacement to the current user's profile."""

    _plugin_discoverable = False
    _scopes = {"core"}

    def __init__(self, repository: TerraAgentProfileRepository):
        self.repository = repository

    @property
    def name(self) -> str:
        return "update_user_profile"

    @property
    def description(self) -> str:
        return (
            "Make one minimal exact edit to the current user's long-lived SOUL.md or USER.md "
            "profile. Use only for an explicit stable user fact, a durable interaction/answer "
            "preference, or a correction to existing profile data. Never store temporary task "
            "state, guesses, raw conversation, project progress, tool output, credentials, or "
            "other secrets. Read the profile shown in the system prompt and supply an exact, "
            "unique old_text fragment. This tool cannot select another user or an arbitrary path."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["soul", "user"],
                    "description": "soul for interaction style; user for stable user facts/preferences",
                },
                "old_text": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 16_000,
                    "description": "Exact unique text currently present in the selected profile",
                },
                "new_text": {
                    "type": "string",
                    "maxLength": 16_000,
                    "description": "Minimal replacement text; may be empty to remove incorrect data",
                },
            },
            "required": ["target", "old_text", "new_text"],
            "additionalProperties": False,
        }

    @property
    def exclusive(self) -> bool:
        return True

    async def execute(self, target: str, old_text: str, new_text: str) -> str:
        try:
            result = self.repository.edit(
                target,
                old_text=old_text,
                new_text=new_text,
            )
        except Exception as exc:
            return f"Profile update was not applied: {exc}"
        return (
            f"Updated {str(result['target']).upper()}.md for the current user "
            f"({result['characters']} characters)."
        )
