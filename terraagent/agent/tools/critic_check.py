"""TerraAgent critic_check tool."""

from __future__ import annotations

import json
from typing import Any

from terraagent.agent.tools.base import Tool, tool_parameters
from terraagent.agent.tools.schema import StringSchema, tool_parameters_schema
from terraagent.runtime.context import current_terraagent_context


def _normalize_tool_history(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        if not value.strip():
            return []
        return [value]
    return [value]


@tool_parameters(
    tool_parameters_schema(
        task=StringSchema("The user task or question being answered"),
        draft=StringSchema("The draft answer or report to review"),
        tool_history={
            "anyOf": [
                {"type": "array", "items": {"type": "object", "additionalProperties": True}},
                {"type": "array", "items": {"type": "string"}},
                {"type": "string"},
            ],
            "description": "Relevant tool evidence and intermediate findings",
        },
        criteria=StringSchema("Optional review criteria or risk focus"),
        required=["draft"],
    )
)
class CriticCheckTool(Tool):
    """Review a TerraAgent draft without redoing the task."""

    _plugin_discoverable = False

    def __init__(self, provider: Any, model: str | None, config: Any):
        self.provider = provider
        self.model = model
        self.config = config

    @property
    def name(self) -> str:
        return "critic_check"

    @property
    def description(self) -> str:
        return (
            "Review a complex TerraAgent draft for unsupported claims, missing evidence, "
            "remote-sensing reasoning mistakes, and unresolved risks. Max two calls per turn."
        )

    @property
    def read_only(self) -> bool:
        return True

    async def execute(
        self,
        draft: str,
        task: str | None = None,
        tool_history: Any = None,
        criteria: str | None = None,
        **kwargs: Any,
    ) -> str:
        ctx = current_terraagent_context()
        if ctx is None:
            return json.dumps(
                {
                    "passed": False,
                    "feedback": "TerraAgentRunContext is not bound.",
                    "stop_reason": "error",
                },
                ensure_ascii=False,
            )
        max_calls = int(getattr(self.config, "max_critic_tool_calls", 2) or 2)
        if ctx.critic_check_calls >= max_calls:
            ctx.critic_max_rounds_reached = True
            return json.dumps(
                {
                    "passed": False,
                    "max_rounds_reached": True,
                    "stop_reason": "critic_max_rounds",
                    "feedback": (
                        "critic_check has already been called twice. Do not call it again. "
                        "Return the latest answer with the critic max-rounds note."
                    ),
                },
                ensure_ascii=False,
            )

        ctx.critic_check_calls += 1
        reviewer_model = getattr(self.config, "critic_model", None) or self.model
        response = await self.provider.chat_with_retry(
            model=reviewer_model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are TerraAgent's critic. Review the draft only; do not redo "
                        "the task. Return only compact JSON with exactly these public keys: "
                        "passed (bool), feedback (string), issues (array of strings), "
                        "confidence (low|medium|high)."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "task": task or "",
                            "draft": draft,
                            "tool_history": _normalize_tool_history(tool_history),
                            "criteria": criteria or "",
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            tools=None,
            tool_choice=None,
            temperature=0,
        )
        if response.finish_reason == "error":
            ctx.last_critic_passed = False
            ctx.last_critic_feedback = response.content or "critic model returned an error"
            if ctx.critic_check_calls >= max_calls:
                ctx.critic_failed_at_max_rounds = True
            return json.dumps(
                {
                    "passed": False,
                    "feedback": ctx.last_critic_feedback,
                    "issues": ["critic_model_error"],
                    "confidence": "low",
                    "critic_call": ctx.critic_check_calls,
                    **(
                        {"max_rounds_reached": True, "stop_reason": "critic_max_rounds"}
                        if ctx.critic_failed_at_max_rounds
                        else {}
                    ),
                },
                ensure_ascii=False,
            )
        content = response.content or "{}"
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            data = {
                "passed": False,
                "feedback": content,
                "issues": ["critic returned non-JSON feedback"],
                "confidence": "low",
            }
        data.setdefault("passed", False)
        data.setdefault("feedback", "")
        data.setdefault("issues", [])
        data.setdefault("confidence", "medium")
        data["critic_call"] = ctx.critic_check_calls
        ctx.last_critic_passed = bool(data.get("passed"))
        ctx.last_critic_feedback = str(data.get("feedback") or "")
        if ctx.critic_check_calls >= max_calls and not ctx.last_critic_passed:
            ctx.critic_failed_at_max_rounds = True
            data["max_rounds_reached"] = True
            data["stop_reason"] = "critic_max_rounds"
        return json.dumps(data, ensure_ascii=False)
