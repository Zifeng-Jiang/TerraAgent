"""Stop-reason helpers shared by TerraAgent exits."""

from __future__ import annotations


def external_stop_reason(stop_reason: str | None) -> str:
    """Map internal runner stop reasons to the public TerraAgent contract."""
    if stop_reason == "ask_user":
        return "ask_user_interrupt"
    return stop_reason or "completed"
