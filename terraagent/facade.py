"""High-level programmatic interface to terraagent."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from terraagent.agent.hook import AgentHook, SDKCaptureHook
from terraagent.agent.loop import TerraAgentLoop


@dataclass(slots=True)
class RunResult:
    """Result of a single agent run."""

    content: str
    tools_used: list[str]
    messages: list[dict[str, Any]]


class TerraAgent:
    """Programmatic facade for running the terraagent agent.

    Usage::

        bot = TerraAgent.from_config()
        result = await bot.run("Summarize this repo", hooks=[MyHook()])
        print(result.content)
    """

    def __init__(self, loop: TerraAgentLoop) -> None:
        self._loop = loop

    @classmethod
    def from_config(
        cls,
        config_path: str | Path | None = None,
    ) -> TerraAgent:
        """Create a TerraAgent instance from a config file.

        Args:
            config_path: Path to ``config.json``.  Defaults to
                ``~/.terraagent/config.json``.
        """
        from terraagent.config.loader import load_config, resolve_config_env_vars
        from terraagent.config.schema import TerraAgentConfig

        resolved: Path | None = None
        if config_path is not None:
            resolved = Path(config_path).expanduser().resolve()
            if not resolved.exists():
                raise FileNotFoundError(f"TerraAgentConfig not found: {resolved}")

        config: TerraAgentConfig = resolve_config_env_vars(load_config(resolved))
        loop = TerraAgentLoop.from_config(config)
        return cls(loop)

    async def run(
        self,
        message: str,
        *,
        session_key: str = "sdk:default",
        hooks: list[AgentHook] | None = None,
    ) -> RunResult:
        """Run the agent once and return the result.

        Args:
            message: The user message to process.
            session_key: Session identifier for conversation isolation.
                Different keys get independent history.
            hooks: Optional lifecycle hooks for this run.
        """
        capture = SDKCaptureHook()
        prev = self._loop._extra_hooks
        base_hooks = list(hooks) if hooks is not None else list(prev or [])
        self._loop._extra_hooks = [capture, *base_hooks]
        try:
            response = await self._loop.process_direct(
                message, session_key=session_key,
            )
        finally:
            self._loop._extra_hooks = prev

        content = (response.content if response else None) or ""
        return RunResult(
            content=content,
            tools_used=capture.tools_used,
            messages=capture.messages,
        )

