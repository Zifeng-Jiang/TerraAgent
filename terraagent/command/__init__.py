"""Slash command routing and built-in handlers."""

from terraagent.command.builtin import register_builtin_commands
from terraagent.command.router import CommandContext, CommandRouter

__all__ = ["CommandContext", "CommandRouter", "register_builtin_commands"]
