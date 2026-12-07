"""Tests for TerraAgent path layout, bootstrap, skills, and cron policy."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from terraagent.agent.context import TerraAgentContextBuilder
from terraagent.agent.loop import TerraAgentLoop
from terraagent.agent.tools.context import ToolContext
from terraagent.agent.tools.registry import ToolRegistry
from terraagent.bus.queue import MessageBus
from terraagent.config.schema import RuntimeConfig, TerraAgentConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.runtime.paths import terraagent_templates_dir
from terraagent.runtime.user_workspace import resolve_terraagent_paths
from terraagent.sandbox.client import TerraAgentSandboxClient, _LocalSandboxBackend
from terraagent.sandbox.registry import register_terraagent_tools
from terraagent.skills.invocation import skill_name_from_read_path
from terraagent.skills.loader import TerraAgentSkillsLoader


def _config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )


def _ctx(config: RuntimeConfig, sender_id: str = "abc123", chat_id: str = "chat-1"):
    return TerraAgentRunContext.from_config(
        config,
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=f"websocket:{chat_id}",
    )


def test_user_skills_dir_created_with_layout(tmp_path: Path) -> None:
    config = _config(tmp_path)
    layout = resolve_terraagent_paths(
        data_root=Path(config.data_root),
        public_datasets_root=None,
        sender_id="abc123",
        chat_id="chat-1",
    )
    assert layout.user_skills_dir == layout.user_workspace_root / "skills"
    assert layout.sandbox_user_skills_dir == "/workspace/skills"
    assert layout.user_skills_dir.is_dir()


def test_bootstrap_loaded_from_package_templates(tmp_path: Path) -> None:
    config = _config(tmp_path)
    builder = TerraAgentContextBuilder(config=config)
    bootstrap = builder._load_bootstrap_files()
    templates_dir = terraagent_templates_dir()
    for filename in TerraAgentContextBuilder.SYSTEM_BOOTSTRAP_FILES:
        source = templates_dir / filename
        if source.is_file():
            assert filename in bootstrap
            assert source.read_text(encoding="utf-8")[:40] in bootstrap


def test_user_skill_overrides_builtin(tmp_path: Path) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        user_skill_dir = ctx.layout.user_skills_dir / "summarize"
        user_skill_dir.mkdir(parents=True, exist_ok=True)
        (user_skill_dir / "SKILL.md").write_text(
            "---\ndescription: user copy\n---\n\n# User Skill\n",
            encoding="utf-8",
        )
        loader = TerraAgentSkillsLoader(runner_client=TerraAgentSandboxClient(config))
        names = {entry["name"]: entry["source"] for entry in loader.list_skills(filter_unavailable=False)}
        assert names.get("summarize") == "user"
        content = loader.load_skill("summarize")
        assert content is not None
        assert "User Skill" in content
    finally:
        reset_terraagent_context(token)


def test_skill_name_from_read_path_recognizes_public_skills() -> None:
    assert skill_name_from_read_path("skills/foo/SKILL.md") == "foo"
    assert skill_name_from_read_path("/workspace/skills/foo/SKILL.md") == "foo"
    assert (
        skill_name_from_read_path("/workspace/public/skills/ESNAD_license_report/SKILL.md")
        == "ESNAD_license_report"
    )
    assert skill_name_from_read_path("/workspace/public/skills/foo/other.md") is None
    assert skill_name_from_read_path("/workspace/public/datasets/foo/SKILL.md") is None


def test_public_skill_listed_and_loaded(tmp_path: Path) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        public_skill_dir = ctx.layout.public_skills_dir / "ESNAD_demo"
        public_skill_dir.mkdir(parents=True, exist_ok=True)
        (public_skill_dir / "SKILL.md").write_text(
            "---\ndescription: public demo\n---\n\n# Public Demo\n",
            encoding="utf-8",
        )
        loader = TerraAgentSkillsLoader(runner_client=TerraAgentSandboxClient(config))
        entry = next(
            e
            for e in loader.list_skills(filter_unavailable=False)
            if e["name"] == "ESNAD_demo"
        )
        assert entry["source"] == "public"
        assert entry["path"] == "/workspace/public/skills/ESNAD_demo/SKILL.md"
        content = loader.load_skill("ESNAD_demo")
        assert content is not None
        assert "Public Demo" in content
    finally:
        reset_terraagent_context(token)


def test_user_skill_overrides_public(tmp_path: Path) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        name = "shared_skill"
        public_skill_dir = ctx.layout.public_skills_dir / name
        public_skill_dir.mkdir(parents=True, exist_ok=True)
        (public_skill_dir / "SKILL.md").write_text(
            "---\ndescription: public copy\n---\n\n# Public Copy\n",
            encoding="utf-8",
        )
        user_skill_dir = ctx.layout.user_skills_dir / name
        user_skill_dir.mkdir(parents=True, exist_ok=True)
        (user_skill_dir / "SKILL.md").write_text(
            "---\ndescription: user copy\n---\n\n# User Copy\n",
            encoding="utf-8",
        )
        loader = TerraAgentSkillsLoader(runner_client=TerraAgentSandboxClient(config))
        names = {
            entry["name"]: entry["source"]
            for entry in loader.list_skills(filter_unavailable=False)
        }
        assert names.get(name) == "user"
        content = loader.load_skill(name)
        assert content is not None
        assert "User Copy" in content
    finally:
        reset_terraagent_context(token)


def test_terraagent_tool_registration_excludes_cron(tmp_path: Path) -> None:
    config = _config(tmp_path)
    registry = ToolRegistry()
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    ctx = ToolContext(
        config=MagicMock(),
        runtime_config=config,
    )
    registered = register_terraagent_tools(
        ctx=ctx,
        registry=registry,
        provider=provider,
        model="test-model",
        include_critic=True,
    )
    assert "cron" not in registered
    assert not registry.has("cron")


def test_agent_loop_always_uses_packaged_templates(tmp_path: Path) -> None:
    config = TerraAgentConfig()
    config.runtime.data_root = str(tmp_path / "TerraAgent")
    config.runtime.sandbox_runner_mode = "local"
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation = MagicMock()
    loop = TerraAgentLoop.from_config(
        config,
        MessageBus(),
        provider=provider,
    )
    assert not hasattr(loop, "workspace")
    bootstrap = loop.context._load_bootstrap_files()
    for filename in loop.context.SYSTEM_BOOTSTRAP_FILES:
        expected = (terraagent_templates_dir() / filename).read_text(encoding="utf-8")
        assert f"## {filename}\n\n{expected}" in bootstrap


@pytest.mark.asyncio
async def test_grep_hit_paths_use_sandbox_prefix(tmp_path: Path) -> None:
    config = _config(tmp_path)
    ctx = _ctx(config)
    token = bind_terraagent_context(ctx)
    try:
        target = ctx.layout.session_root / "work" / "notes.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("hello terraagent grep\n", encoding="utf-8")
        result = await _LocalSandboxBackend._grep(
            {"pattern": "terraagent", "path": "work"},
            ctx,
        )
        assert f"{ctx.layout.sandbox_session_root}/work/notes.txt:1:" in result
    finally:
        reset_terraagent_context(token)
