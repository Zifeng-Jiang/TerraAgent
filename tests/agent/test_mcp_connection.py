"""Tests for MCP connection lifecycle in TerraAgentLoop."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from terraagent.agent.loop import TerraAgentLoop
from terraagent.bus.queue import MessageBus


def _make_loop(tmp_path, *, mcp_servers: dict | None = None) -> TerraAgentLoop:
    bus = MessageBus()
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation.max_tokens = 4096
    return TerraAgentLoop(
        bus=bus,
        provider=provider,
        model="test-model",
        mcp_servers=mcp_servers or {"test": object()},
    )


@pytest.mark.asyncio
async def test_connect_mcp_retries_when_no_servers_connect(tmp_path, monkeypatch: pytest.MonkeyPatch):
    loop = _make_loop(tmp_path)
    attempts = 0

    async def _fake_connect(_servers, _registry, **_kwargs):
        nonlocal attempts
        attempts += 1
        return {}

    monkeypatch.setattr("terraagent.agent.tools.mcp.connect_mcp_servers", _fake_connect)

    await loop._connect_mcp()
    await loop._connect_mcp()

    assert attempts == 2
    assert loop._mcp_connected is False
    assert loop._mcp_stacks == {}
