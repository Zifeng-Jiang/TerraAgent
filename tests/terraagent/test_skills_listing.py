from pathlib import Path

import pytest

from terraagent.agent.context import TerraAgentContextBuilder
from terraagent.agent.hook import AgentHookContext
from terraagent.agent.runner import TerraAgentRunner
from terraagent.config.schema import RuntimeConfig
from terraagent.providers.base import ToolCallRequest
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.sandbox.client import TerraAgentSandboxClient
from terraagent.sandbox.tools import TerraAgentReadFileTool
from terraagent.session.manager import Session
from terraagent.skills.invocation import (
    INVOKED_SKILLS_KEY,
    TerraAgentSkillInvocationHook,
)
from terraagent.skills.listing import (
    ENV_CHAR_BUDGET,
    SkillListingOptions,
    format_skills_listing,
    listing_char_budget,
    string_width,
)
from terraagent.skills.loader import TerraAgentSkillsLoader


def _write_skill(
    root: Path,
    name: str,
    *,
    description: str,
    when_to_use: str | None = None,
    body: str = "# Skill\n\nBody",
) -> None:
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    lines = ["---", f"description: {description!r}"]
    if when_to_use is not None:
        lines.append(f"when_to_use: {when_to_use!r}")
    lines.extend(["---", "", body])
    (skill_dir / "SKILL.md").write_text("\n".join(lines), encoding="utf-8")


def _loader(tmp_path: Path) -> TerraAgentSkillsLoader:
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    return TerraAgentSkillsLoader(builtin_skills_dir=builtin)


def test_listing_budget_uses_context_window_default_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_CHAR_BUDGET, raising=False)
    assert listing_char_budget(SkillListingOptions(context_window_tokens=100_000)) == 4_000
    assert listing_char_budget(SkillListingOptions()) == 8_000

    monkeypatch.setenv(ENV_CHAR_BUDGET, "123")
    assert listing_char_budget(SkillListingOptions(context_window_tokens=100_000)) == 123


def test_string_width_counts_cjk_as_double_width() -> None:
    assert string_width("遥感A") == 5


def test_when_to_use_is_appended_to_listing_description(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    _write_skill(
        loader.builtin_skills,
        "ship_detection",
        description="Detect ships",
        when_to_use="Use for SAR scenes",
    )

    listing = format_skills_listing(loader, options=SkillListingOptions(char_budget=1_000))

    assert "- ship_detection: Detect ships - Use for SAR scenes" in listing


def test_over_budget_uses_middle_truncated_description_tier(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    _write_skill(loader.builtin_skills, "alpha", description="A" * 80)
    _write_skill(loader.builtin_skills, "beta", description="B" * 80)

    listing = format_skills_listing(loader, options=SkillListingOptions(char_budget=90))

    assert "- alpha: " in listing
    assert "- beta: " in listing
    assert "…" in listing
    assert string_width(listing) <= 90


def test_over_budget_names_only_below_min_description_length(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    _write_skill(loader.builtin_skills, "alpha", description="A" * 80)
    _write_skill(loader.builtin_skills, "beta", description="B" * 80)

    listing = format_skills_listing(loader, options=SkillListingOptions(char_budget=30))

    assert listing == "- alpha\n- beta"


def test_bundled_skill_keeps_full_description_when_others_degrade(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    core_desc = "C" * 60
    _write_skill(loader.builtin_skills, "core", description=core_desc)
    _write_skill(loader.builtin_skills, "alpha", description="A" * 80)

    listing = format_skills_listing(
        loader,
        options=SkillListingOptions(char_budget=80, bundled=frozenset({"core"})),
    )

    assert f"- core: {core_desc}" in listing
    assert "- alpha" in listing
    assert "- alpha:" not in listing


def test_terraagent_context_builder_uses_current_context_window(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    desc = "A" * 80
    _write_skill(loader.builtin_skills, "alpha", description=desc)
    builder = TerraAgentContextBuilder(
        config=RuntimeConfig(sandbox_runner_mode="local"),
        context_window_tokens=1_000,
    )
    builder.skills = loader

    small_prompt = builder.build_system_prompt(session_metadata={})
    builder.set_context_window_tokens(100_000)
    large_prompt = builder.build_system_prompt(session_metadata={})

    assert f"- alpha: {desc}" not in small_prompt
    assert "…" in small_prompt
    assert f"- alpha: {desc}" in large_prompt


@pytest.mark.asyncio
async def test_read_file_skill_alias_returns_skill_markdown(tmp_path: Path) -> None:
    config = RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )
    ctx = TerraAgentRunContext.from_config(
        config,
        sender_id="user1",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    _write_skill(ctx.layout.user_skills_dir, "alpha", description="Alpha", body="# Alpha\n\nLoaded")
    tool = TerraAgentReadFileTool(TerraAgentSandboxClient(config))
    token = bind_terraagent_context(ctx)
    try:
        result = await tool.execute(path="skills/alpha/SKILL.md")
    finally:
        reset_terraagent_context(token)

    assert "# Alpha" in result
    assert "Loaded" in result


@pytest.mark.asyncio
async def test_skill_invocation_hook_tracks_and_injects_body(tmp_path: Path) -> None:
    loader = _loader(tmp_path)
    _write_skill(loader.builtin_skills, "alpha", description="Alpha", body="# Alpha\n\nLoaded")
    session = Session(key="websocket:chat-1")
    hook = TerraAgentSkillInvocationHook(loader, session=session)
    messages = [{"role": "system", "content": "system"}]

    await hook.after_iteration(
        AgentHookContext(
            iteration=0,
            messages=messages,
            tool_calls=[
                ToolCallRequest(
                    id="call_1",
                    name="read_file",
                    arguments={"path": "skills/alpha/SKILL.md"},
                )
            ],
            tool_results=["# Alpha\n\nLoaded"],
        )
    )

    invoked = session.metadata[INVOKED_SKILLS_KEY]
    assert ":alpha" in invoked
    assert "Base directory for this skill:" in invoked[":alpha"]["content"]
    assert "# Invoked Skills" in messages[0]["content"]
    assert "# Alpha" in messages[0]["content"]


def test_invoked_skill_system_section_survives_microcompact() -> None:
    messages = [
        {"role": "system", "content": "# Invoked Skills\n\n### Skill: alpha\n\nLoaded"},
        *[
            {"role": "tool", "name": "read_file", "content": "x" * 600, "tool_call_id": f"c{i}"}
            for i in range(12)
        ],
    ]

    compacted = TerraAgentRunner._microcompact(messages)

    assert "# Invoked Skills" in compacted[0]["content"]
    assert any("omitted from context" in message["content"] for message in compacted[1:])
