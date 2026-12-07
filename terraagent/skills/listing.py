"""TerraAgent skill discovery listing with a Claude-Code-style budget."""

from __future__ import annotations

import math
import os
import unicodedata
from dataclasses import dataclass

from terraagent.skills.loader import TerraAgentSkillsLoader

CHARS_PER_TOKEN = 4
SKILL_BUDGET_CONTEXT_PERCENT = 0.01
DEFAULT_CHAR_BUDGET = 8_000
MAX_LISTING_DESC_CHARS = 250
MIN_DESC_LENGTH = 20
ENV_CHAR_BUDGET = "TERRAAGENT_SKILL_LIST_CHAR_BUDGET"


@dataclass(frozen=True, slots=True)
class SkillListingOptions:
    context_window_tokens: int | None = None
    bundled: frozenset[str] = frozenset()
    char_budget: int | None = None


def string_width(text: str) -> int:
    width = 0
    for char in text:
        width += 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1
    return width


def truncate_display_width(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if string_width(text) <= max_width:
        return text
    if max_width <= 1:
        return "…"[:max_width]
    out: list[str] = []
    used = 0
    for char in text:
        char_width = 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1
        if used + char_width > max_width - 1:
            break
        out.append(char)
        used += char_width
    return "".join(out).rstrip() + "…"


def _positive_int(value: object) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def listing_char_budget(options: SkillListingOptions | None = None) -> int:
    opts = options or SkillListingOptions()
    env_budget = _positive_int(os.environ.get(ENV_CHAR_BUDGET))
    if env_budget is not None:
        return env_budget
    if opts.char_budget is not None:
        return max(0, opts.char_budget)
    if opts.context_window_tokens and opts.context_window_tokens > 0:
        return math.floor(
            opts.context_window_tokens * CHARS_PER_TOKEN * SKILL_BUDGET_CONTEXT_PERCENT
        )
    return DEFAULT_CHAR_BUDGET


def _skill_description(loader: TerraAgentSkillsLoader, name: str) -> str:
    meta = loader.get_skill_metadata(name) or {}
    desc = meta.get("description")
    when_to_use = meta.get("when_to_use", meta.get("whenToUse"))
    parts = [
        value.strip()
        for value in (desc, when_to_use)
        if isinstance(value, str) and value.strip()
    ]
    return " - ".join(parts) if parts else name


def _render_line(
    loader: TerraAgentSkillsLoader,
    entry: dict[str, str],
    *,
    names_only: bool,
    width: int,
) -> str:
    name = entry["name"]
    if names_only:
        return f"- {name}"
    desc = truncate_display_width(_skill_description(loader, name), width)
    return f"- {name}: {desc}"


def _lines_width(lines: list[str]) -> int:
    if not lines:
        return 0
    return sum(string_width(line) for line in lines) + len(lines) - 1


def format_skills_listing(
    loader: TerraAgentSkillsLoader,
    *,
    options: SkillListingOptions | None = None,
    exclude: set[str] | None = None,
) -> str:
    opts = options or SkillListingOptions()
    entries = [
        entry for entry in loader.list_skills(filter_unavailable=False)
        if not exclude or entry["name"] not in exclude
    ]
    if not entries:
        return ""

    entries.sort(key=lambda e: (e["name"] not in opts.bundled, e["name"]))
    char_budget = listing_char_budget(opts)

    full_lines = [
        _render_line(loader, entry, names_only=False, width=MAX_LISTING_DESC_CHARS)
        for entry in entries
    ]
    if _lines_width(full_lines) <= char_budget:
        return "\n".join(full_lines)

    bundled_entries = [entry for entry in entries if entry["name"] in opts.bundled]
    other_entries = [entry for entry in entries if entry["name"] not in opts.bundled]
    bundled_lines = [
        _render_line(loader, entry, names_only=False, width=MAX_LISTING_DESC_CHARS)
        for entry in bundled_entries
    ]
    bundled_width = _lines_width(bundled_lines)
    remaining_budget = char_budget - bundled_width
    if bundled_lines and other_entries:
        remaining_budget -= 1  # newline between bundled and non-bundled groups

    other_lines: list[str] = []
    if other_entries:
        fixed_width = sum(string_width(f"- {entry['name']}: ") for entry in other_entries)
        newline_width = max(0, len(other_entries) - 1)
        desc_budget = remaining_budget - fixed_width - newline_width
        max_desc_len = math.floor(desc_budget / len(other_entries))
        if max_desc_len >= MIN_DESC_LENGTH:
            other_lines = [
                _render_line(loader, entry, names_only=False, width=max_desc_len)
                for entry in other_entries
            ]
        else:
            other_lines = [
                _render_line(loader, entry, names_only=True, width=MAX_LISTING_DESC_CHARS)
                for entry in other_entries
            ]

    lines = bundled_lines + other_lines
    if _lines_width(lines) <= char_budget:
        return "\n".join(lines)

    kept: list[str] = []
    used = 0
    fallback_lines = bundled_lines + [
        _render_line(loader, entry, names_only=True, width=MAX_LISTING_DESC_CHARS)
        for entry in other_entries
    ]
    for line in fallback_lines:
        projected = used + string_width(line) + (1 if kept else 0)
        if kept and projected > char_budget:
            break
        kept.append(line)
        used = projected
    return "\n".join(kept)
