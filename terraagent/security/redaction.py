"""Secret redaction helpers for tool and final outputs."""

from __future__ import annotations

import re
from typing import Any

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[^'\"\s]{8,}", re.I),
    re.compile(r"\b[A-Za-z0-9_]*KEY[A-Za-z0-9_]*\s*=\s*[^;\s]{8,}"),
)


def redact_secrets(value: Any) -> Any:
    """Redact likely secrets from strings, lists, and dictionaries."""
    if isinstance(value, str):
        text = value
        for pattern in _SECRET_PATTERNS:
            text = pattern.sub(lambda m: _redacted_assignment(m.group(0)), text)
        return text
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_secrets(item) for key, item in value.items()}
    return value


def _redacted_assignment(text: str) -> str:
    if "=" in text:
        return text.split("=", 1)[0] + "=<redacted>"
    if ":" in text:
        return text.split(":", 1)[0] + ":<redacted>"
    return "<redacted>"

