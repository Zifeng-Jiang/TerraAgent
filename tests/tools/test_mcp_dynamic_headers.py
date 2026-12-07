"""Tests for per-request TerraAgent identity headers on MCP HTTP transports."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from terraagent.agent.tools.mcp import (
    _IDENTITY_HEADER_SESSION,
    _IDENTITY_HEADER_USER,
    _identity_headers_from_context,
    _make_streamable_http_client,
    _mcp_identity_scope,
    _mcp_inject_identity_request_hook,
    _mcp_should_inject_identity,
    _pending_mcp_identity,
)
from terraagent.config.schema import MCPServerConfig, RuntimeConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)


def _terra_config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )


def _ctx(
    config: RuntimeConfig,
    *,
    sender_id: str = "uid_a",
    chat_id: str = "chat-1",
) -> TerraAgentRunContext:
    return TerraAgentRunContext.from_config(
        config,
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=f"websocket:{chat_id}",
    )


def test_identity_headers_empty_without_context() -> None:
    assert _identity_headers_from_context() == {}


def test_identity_headers_from_bound_context(tmp_path: Path) -> None:
    config = _terra_config(tmp_path)
    ctx = _ctx(config, sender_id="user-42", chat_id="session-99")
    token = bind_terraagent_context(ctx)
    try:
        assert _identity_headers_from_context() == {
            _IDENTITY_HEADER_USER: "user-42",
            _IDENTITY_HEADER_SESSION: "session-99",
        }
    finally:
        reset_terraagent_context(token)


@pytest.mark.asyncio
async def test_request_hook_injects_identity_headers(tmp_path: Path) -> None:
    config = _terra_config(tmp_path)
    ctx = _ctx(config, sender_id="uid_a", chat_id="chat_1")
    token = bind_terraagent_context(ctx)
    hook = _mcp_inject_identity_request_hook("rsmodel")
    try:
        async with _mcp_identity_scope("rsmodel"):
            request = httpx.Request("GET", "http://example.com/mcp")
            await hook(request)
            assert request.headers[_IDENTITY_HEADER_USER] == "uid_a"
            assert request.headers[_IDENTITY_HEADER_SESSION] == "chat_1"
    finally:
        reset_terraagent_context(token)
        _pending_mcp_identity.clear()


@pytest.mark.asyncio
async def test_request_hook_overrides_static_identity_headers(tmp_path: Path) -> None:
    config = _terra_config(tmp_path)
    ctx = _ctx(config, sender_id="dynamic-user", chat_id="dynamic-chat")
    token = bind_terraagent_context(ctx)
    hook = _mcp_inject_identity_request_hook("rsmodel")
    try:
        async with _mcp_identity_scope("rsmodel"):
            request = httpx.Request(
                "GET",
                "http://example.com/mcp",
                headers={
                    _IDENTITY_HEADER_USER: "static-user",
                    _IDENTITY_HEADER_SESSION: "static-chat",
                    "X-Api-Key": "keep-me",
                },
            )
            await hook(request)
            assert request.headers[_IDENTITY_HEADER_USER] == "dynamic-user"
            assert request.headers[_IDENTITY_HEADER_SESSION] == "dynamic-chat"
            assert request.headers["X-Api-Key"] == "keep-me"
    finally:
        reset_terraagent_context(token)
        _pending_mcp_identity.clear()


def test_mcp_should_inject_identity_requires_all_flags(tmp_path: Path) -> None:
    terra = _terra_config(tmp_path)
    cfg_on = MCPServerConfig(inject_identity_headers=True)
    cfg_off = MCPServerConfig(inject_identity_headers=False)

    assert _mcp_should_inject_identity("rsmodel", cfg_on, terra) is True
    assert _mcp_should_inject_identity("RSMODEL", cfg_on, terra) is True
    assert _mcp_should_inject_identity("general", cfg_on, terra) is False
    assert _mcp_should_inject_identity("rsmodel", cfg_off, terra) is False
    assert _mcp_should_inject_identity("rsmodel", cfg_on, None) is False

    no_identity_servers = RuntimeConfig(
        data_root=str(tmp_path),
        mcp_identity_servers=[],
    )
    assert _mcp_should_inject_identity("rsmodel", cfg_on, no_identity_servers) is False


def test_streamable_client_has_hook_when_inject_enabled() -> None:
    cfg = MCPServerConfig(headers={"X-Api-Key": "secret"})
    client = _make_streamable_http_client(cfg, inject_identity=True, server_name="rsmodel")
    assert client.event_hooks is not None
    assert len(client.event_hooks["request"]) == 1


def test_streamable_client_no_hook_when_inject_disabled() -> None:
    cfg = MCPServerConfig()
    client = _make_streamable_http_client(cfg, inject_identity=False, server_name="rsmodel")
    assert client.event_hooks is None or not client.event_hooks.get("request")
