"""Focused tests for TerraAgent sandbox list_dir recursion and the glob tool."""

from pathlib import Path

import pytest

from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import TerraAgentRunContext
from terraagent.sandbox.client import _LocalSandboxBackend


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
        create_layout=True,
    )


def _seed_tree(ctx: TerraAgentRunContext) -> None:
    root = ctx.layout.session_root
    (root / "work" / "sub" / "deep").mkdir(parents=True, exist_ok=True)
    (root / "work" / "top.txt").write_text("a", encoding="utf-8")
    (root / "work" / "sub" / "mid.txt").write_text("b", encoding="utf-8")
    (root / "work" / "sub" / "deep" / "leaf.tif").write_text("c", encoding="utf-8")


@pytest.mark.asyncio
async def test_list_dir_recursive_returns_nested_entries(tmp_path: Path) -> None:
    ctx = _ctx(_config(tmp_path))
    _seed_tree(ctx)

    # leaf.tif is 4 levels below session root, deeper than the default depth=3,
    # so request depth=4 explicitly to reach it.
    out = await _LocalSandboxBackend.run(
        "list_dir", {"path": ".", "recursive": True, "depth": 4}, ctx
    )

    assert "work/" in out
    assert "work/sub/mid.txt" in out
    assert "work/sub/deep/leaf.tif" in out


@pytest.mark.asyncio
async def test_list_dir_recursive_default_depth_truncates_fourth_level(tmp_path: Path) -> None:
    ctx = _ctx(_config(tmp_path))
    _seed_tree(ctx)

    # Without an explicit depth, recursive listing defaults to depth=3:
    # work/sub/deep/ (depth 3) shows, but work/sub/deep/leaf.tif (depth 4) is dropped.
    out = await _LocalSandboxBackend.run(
        "list_dir", {"path": ".", "recursive": True}, ctx
    )

    assert "work/sub/deep/" in out
    assert "work/sub/mid.txt" in out
    assert "work/sub/deep/leaf.tif" not in out


@pytest.mark.asyncio
async def test_list_dir_depth_limits_levels(tmp_path: Path) -> None:
    ctx = _ctx(_config(tmp_path))
    _seed_tree(ctx)

    out = await _LocalSandboxBackend.run(
        "list_dir", {"path": "work", "recursive": True, "depth": 1}, ctx
    )

    # depth=1 lists direct children only.
    assert "top.txt" in out
    assert "sub/" in out
    assert "sub/mid.txt" not in out


@pytest.mark.asyncio
async def test_list_dir_recursive_skips_internal_dirs(tmp_path: Path) -> None:
    ctx = _ctx(_config(tmp_path))
    _seed_tree(ctx)
    # history/ holds internal session state and must not be exposed recursively.
    (ctx.layout.session_history_dir / "agent.jsonl").write_text("{}", encoding="utf-8")

    out = await _LocalSandboxBackend.run(
        "list_dir", {"path": ".", "recursive": True}, ctx
    )

    assert "history" not in out
    assert "agent.jsonl" not in out


@pytest.mark.asyncio
async def test_list_dir_recursive_truncates_at_max_entries(tmp_path: Path) -> None:
    ctx = _ctx(_config(tmp_path))
    _seed_tree(ctx)

    out = await _LocalSandboxBackend.run(
        "list_dir", {"path": "work", "recursive": True, "max_entries": 1}, ctx
    )

    assert "truncated, showing first 1 of" in out


@pytest.mark.asyncio
async def test_glob_locates_deep_file_and_maps_sandbox_path(tmp_path: Path) -> None:
    ctx = _ctx(_config(tmp_path))
    _seed_tree(ctx)

    out = await _LocalSandboxBackend.run(
        "glob", {"path": ".", "pattern": "**/*.tif"}, ctx
    )

    expected = f"{ctx.layout.sandbox_session_root}/work/sub/deep/leaf.tif"
    assert out.strip() == expected


@pytest.mark.asyncio
async def test_glob_no_match_returns_message(tmp_path: Path) -> None:
    ctx = _ctx(_config(tmp_path))
    _seed_tree(ctx)

    out = await _LocalSandboxBackend.run(
        "glob", {"path": ".", "pattern": "**/*.nope"}, ctx
    )

    assert out == "No matches"


@pytest.mark.asyncio
async def test_glob_rejects_parent_traversal_pattern(tmp_path: Path) -> None:
    ctx = _ctx(_config(tmp_path))
    _seed_tree(ctx)

    out = await _LocalSandboxBackend.run(
        "glob", {"path": ".", "pattern": "../**/*.txt"}, ctx
    )

    assert out.startswith("Error")


@pytest.mark.asyncio
async def test_glob_rejects_absolute_pattern(tmp_path: Path) -> None:
    ctx = _ctx(_config(tmp_path))
    _seed_tree(ctx)

    out = await _LocalSandboxBackend.run(
        "glob", {"path": ".", "pattern": "/etc/*"}, ctx
    )

    assert out.startswith("Error")
