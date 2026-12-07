"""End-to-end tests for the embedded webui's HTTP routes on the WebSocket channel."""

import asyncio
import functools
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from terraagent.channels.websocket import WebSocketChannel
from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.session.manager import Session, TerraAgentSessionManager

_PORT = 29900
_DEFAULT_SENDER_ID = "webui-user"


def _ch(
    bus: Any,
    *,
    session_manager: TerraAgentSessionManager | None = None,
    static_dist_path: Path | None = None,
    port: int = _PORT,
    runtime_model_name: Any | None = None,
    **extra: Any,
) -> WebSocketChannel:
    cfg: dict[str, Any] = {
        "enabled": True,
        "allowFrom": ["*"],
        "host": "127.0.0.1",
        "port": port,
        "path": "/",
        "websocketRequiresToken": False,
    }
    cfg.update(extra)
    ws_kwargs: dict[str, Any] = {
        "session_manager": session_manager,
        "static_dist_path": static_dist_path,
    }
    if runtime_model_name is not None:
        ws_kwargs["runtime_model_name"] = runtime_model_name
    return WebSocketChannel(
        cfg,
        bus,
        **ws_kwargs,
    )


@pytest.fixture()
def bus() -> MagicMock:
    b = MagicMock()
    b.publish_inbound = AsyncMock()
    return b


async def _http_get(
    url: str, headers: dict[str, str] | None = None
) -> httpx.Response:
    return await asyncio.to_thread(
        functools.partial(httpx.get, url, headers=headers or {}, timeout=5.0)
    )


def _context_for_session(
    manager: TerraAgentSessionManager,
    key: str,
    *,
    sender_id: str = _DEFAULT_SENDER_ID,
) -> TerraAgentRunContext:
    chat_id = key.split(":", 1)[1] if ":" in key else key
    return TerraAgentRunContext.from_config(
        manager.config,
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=key,
    )


def _session_exists(
    manager: TerraAgentSessionManager,
    key: str,
    *,
    sender_id: str = _DEFAULT_SENDER_ID,
) -> bool:
    ctx = _context_for_session(manager, key, sender_id=sender_id)
    token = bind_terraagent_context(ctx)
    try:
        return manager.read_session_file(key) is not None
    finally:
        reset_terraagent_context(token)


def _identity_headers(sender_id: str = _DEFAULT_SENDER_ID) -> dict[str, str]:
    return {"X-TerraAgent-Sender-Id": sender_id}


def _seed_session(workspace: Path, key: str = "websocket:test") -> TerraAgentSessionManager:
    sm = TerraAgentSessionManager(_terra_config(workspace))
    s = Session(key=key)
    s.add_message("user", "hi")
    s.add_message("assistant", "hello back")
    ctx = _context_for_session(sm, key)
    token = bind_terraagent_context(ctx)
    try:
        sm.save(s)
    finally:
        reset_terraagent_context(token)
    return sm


def _seed_many(workspace: Path, keys: list[str]) -> TerraAgentSessionManager:
    sm = TerraAgentSessionManager(_terra_config(workspace))
    for k in keys:
        s = Session(key=k)
        s.add_message("user", f"hi from {k}")
        ctx = _context_for_session(sm, k)
        token = bind_terraagent_context(ctx)
        try:
            sm.save(s)
        finally:
            reset_terraagent_context(token)
    return sm


def _terra_config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )


def _terra_channel(
    bus: Any,
    tmp_path: Path,
    *,
    port: int = _PORT,
) -> tuple[WebSocketChannel, TerraAgentSessionManager, RuntimeConfig]:
    config = _terra_config(tmp_path)
    manager = TerraAgentSessionManager(config)
    channel = WebSocketChannel(
        {
            "enabled": True,
            "allowFrom": ["*"],
            "host": "127.0.0.1",
            "port": port,
            "path": "/",
            "websocketRequiresToken": False,
        },
        bus,
        session_manager=manager,
    )
    return channel, manager, config


def _save_terra_session(
    manager: TerraAgentSessionManager,
    config: RuntimeConfig,
    *,
    sender_id: str,
    chat_id: str,
    text: str,
) -> None:
    key = f"websocket:{chat_id}"
    ctx = TerraAgentRunContext.from_config(
        config,
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=key,
    )
    token = bind_terraagent_context(ctx)
    try:
        session = manager.get_or_create(key)
        session.add_message("user", text)
        manager.save(session)
    finally:
        reset_terraagent_context(token)


class _ApiReq:
    def __init__(self, path: str, token: str):
        self.path = path
        self.headers = {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_bootstrap_returns_token_for_localhost(
    bus: MagicMock, tmp_path: Path
) -> None:
    sm = _seed_session(tmp_path)
    channel = _ch(bus, session_manager=sm, port=29901)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        resp = await _http_get("http://127.0.0.1:29901/webui/bootstrap")
        assert resp.status_code == 200
        body = resp.json()
        assert body["token"].startswith("tawt_")
        assert body["ws_path"] == "/"
        assert body["expires_in"] > 0
        assert isinstance(body.get("model_name"), str)
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_sessions_routes_require_bearer_token(
    bus: MagicMock, tmp_path: Path
) -> None:
    sm = _seed_session(tmp_path, key="websocket:abc")
    channel = _ch(bus, session_manager=sm, port=29902)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        # Unauthenticated → 401.
        deny = await _http_get("http://127.0.0.1:29902/api/sessions")
        assert deny.status_code == 401

        # Mint a token via bootstrap, then call the API with it.
        boot = await _http_get(
            "http://127.0.0.1:29902/webui/bootstrap",
            headers=_identity_headers(),
        )
        token = boot.json()["token"]
        auth = {"Authorization": f"Bearer {token}"}

        listing = await _http_get("http://127.0.0.1:29902/api/sessions", headers=auth)
        assert listing.status_code == 200
        keys = [s["key"] for s in listing.json()["sessions"]]
        assert "websocket:abc" in keys
        # Server stays an opaque source: filesystem paths must not leak to the wire.
        assert all("path" not in s for s in listing.json()["sessions"])

        msgs = await _http_get(
            "http://127.0.0.1:29902/api/sessions/websocket:abc/messages",
            headers=auth,
        )
        assert msgs.status_code == 200
        body = msgs.json()
        assert body["key"] == "websocket:abc"
        assert [m["role"] for m in body["messages"]] == ["user", "assistant"]
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_sessions_list_only_returns_websocket_sessions_by_default(
    bus: MagicMock, tmp_path: Path
) -> None:
    # Seed a realistic multi-channel disk state: CLI, Slack, Lark and
    # websocket sessions all live in the same ``sessions/`` directory.
    sm = _seed_many(
        tmp_path,
        [
            "cli:direct",
            "slack:C123",
            "lark:oc_abc",
            "websocket:alpha",
            "websocket:beta",
        ],
    )
    channel = _ch(bus, session_manager=sm, port=29906)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        boot = await _http_get(
            "http://127.0.0.1:29906/webui/bootstrap",
            headers=_identity_headers(),
        )
        token = boot.json()["token"]
        auth = {"Authorization": f"Bearer {token}"}

        listing = await _http_get(
            "http://127.0.0.1:29906/api/sessions", headers=auth
        )
        assert listing.status_code == 200
        keys = {s["key"] for s in listing.json()["sessions"]}
        # Only websocket-channel sessions are part of the webui surface; CLI /
        # Slack / Lark rows would be non-resumable from the browser.
        assert keys == {"websocket:alpha", "websocket:beta"}
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_session_delete_removes_file(
    bus: MagicMock, tmp_path: Path
) -> None:
    sm = _seed_session(tmp_path, key="websocket:doomed")
    channel = _ch(bus, session_manager=sm, port=29903)
    ctx = _context_for_session(sm, "websocket:doomed")
    transcript_key = channel._webui_transcript_key(
        "doomed",
        sender_id=_DEFAULT_SENDER_ID,
    )
    transcript_store = channel._get_transcript_store()
    transcript_store.append_object(
        ctx,
        transcript_key,
        {"event": "user", "chat_id": "doomed", "text": "x"},
        flush=True,
    )
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        boot = await _http_get(
            "http://127.0.0.1:29903/webui/bootstrap",
            headers=_identity_headers(),
        )
        token = boot.json()["token"]
        auth = {"Authorization": f"Bearer {token}"}

        assert _session_exists(sm, "websocket:doomed")
        assert transcript_store.read_lines(ctx, transcript_key)
        resp = await _http_get(
            "http://127.0.0.1:29903/api/sessions/websocket:doomed/delete",
            headers=auth,
        )
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
        assert not _session_exists(sm, "websocket:doomed")
        assert transcript_store.read_lines(ctx, transcript_key) == []
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_session_routes_accept_percent_encoded_websocket_keys(
    bus: MagicMock, tmp_path: Path
) -> None:
    sm = _seed_session(tmp_path, key="websocket:encoded-key")
    channel = _ch(bus, session_manager=sm, port=29910)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        boot = await _http_get(
            "http://127.0.0.1:29910/webui/bootstrap",
            headers=_identity_headers(),
        )
        token = boot.json()["token"]
        auth = {"Authorization": f"Bearer {token}"}

        msgs = await _http_get(
            "http://127.0.0.1:29910/api/sessions/websocket%3Aencoded-key/messages",
            headers=auth,
        )
        assert msgs.status_code == 200
        assert msgs.json()["key"] == "websocket:encoded-key"

        assert _session_exists(sm, "websocket:encoded-key")
        deleted = await _http_get(
            "http://127.0.0.1:29910/api/sessions/websocket%3Aencoded-key/delete",
            headers=auth,
        )
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert not _session_exists(sm, "websocket:encoded-key")
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_session_routes_reject_non_websocket_keys(
    bus: MagicMock, tmp_path: Path
) -> None:
    sm = _seed_many(
        tmp_path,
        [
            "websocket:kept",
            "cli:direct",
            "slack:C123",
        ],
    )
    channel = _ch(bus, session_manager=sm, port=29909)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        boot = await _http_get(
            "http://127.0.0.1:29909/webui/bootstrap",
            headers=_identity_headers(),
        )
        token = boot.json()["token"]
        auth = {"Authorization": f"Bearer {token}"}

        # The webui list already hides non-websocket sessions; handcrafted URLs
        # should hit the same boundary rather than exposing or deleting them.
        msgs = await _http_get(
            "http://127.0.0.1:29909/api/sessions/cli:direct/messages",
            headers=auth,
        )
        assert msgs.status_code == 404

        assert _session_exists(sm, "slack:C123")
        deny_delete = await _http_get(
            "http://127.0.0.1:29909/api/sessions/slack:C123/delete",
            headers=auth,
        )
        assert deny_delete.status_code == 404
        assert _session_exists(sm, "slack:C123")
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_session_routes_reject_invalid_key(
    bus: MagicMock, tmp_path: Path
) -> None:
    sm = _seed_session(tmp_path)
    channel = _ch(bus, session_manager=sm, port=29904)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        boot = await _http_get(
            "http://127.0.0.1:29904/webui/bootstrap",
            headers=_identity_headers(),
        )
        token = boot.json()["token"]
        auth = {"Authorization": f"Bearer {token}"}

        # Invalid characters in the key -> regex match fails -> 404
        # (route doesn't match, falls through to channel 404).
        resp = await _http_get(
            "http://127.0.0.1:29904/api/sessions/bad%20key/messages",
            headers=auth,
        )
        assert resp.status_code in {400, 404}
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_static_serves_index_when_dist_present(
    bus: MagicMock, tmp_path: Path
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>nbweb</title>")
    (dist / "favicon.svg").write_text("<svg/>")
    sm = _seed_session(tmp_path / "ws_state")
    channel = _ch(bus, session_manager=sm, static_dist_path=dist, port=29905)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        # Bare ``GET /`` is a browser opening the app: it must return the SPA
        # index.html, not the WS-upgrade handler's 401/426.
        root = await _http_get("http://127.0.0.1:29905/")
        assert root.status_code == 200
        assert "nbweb" in root.text
        asset = await _http_get("http://127.0.0.1:29905/favicon.svg")
        assert asset.status_code == 200
        assert "<svg" in asset.text
        # Unknown SPA route falls back to index.html.
        spa = await _http_get("http://127.0.0.1:29905/sessions/abc")
        assert spa.status_code == 200
        assert "nbweb" in spa.text
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_static_rejects_path_traversal(
    bus: MagicMock, tmp_path: Path
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("ok")
    secret = tmp_path / "secret.txt"
    secret.write_text("classified")
    channel = _ch(bus, static_dist_path=dist, port=29906)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        resp = await _http_get("http://127.0.0.1:29906/../secret.txt")
        # Normalized by httpx into /secret.txt → falls back to index.html, not 'classified'.
        assert "classified" not in resp.text
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_unknown_route_returns_404(bus: MagicMock) -> None:
    channel = _ch(bus, port=29907)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        resp = await _http_get("http://127.0.0.1:29907/api/unknown")
        assert resp.status_code == 404
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_api_token_pool_purges_expired(bus: MagicMock, tmp_path: Path) -> None:
    sm = _seed_session(tmp_path)
    channel = _ch(bus, session_manager=sm, port=29908)
    # Don't start a server — directly inject and validate.
    import time as _time
    channel._api_tokens["expired"] = _time.monotonic() - 1
    channel._api_tokens["live"] = _time.monotonic() + 60

    class _FakeReq:
        path = "/api/sessions"
        headers = {"Authorization": "Bearer expired"}

    assert channel._check_api_token(_FakeReq()) is False

    class _LiveReq:
        path = "/api/sessions"
        headers = {"Authorization": "Bearer live"}

    assert channel._check_api_token(_LiveReq()) is True


def test_terraagent_sessions_list_binds_api_token_identity(
    bus: MagicMock,
    tmp_path: Path,
) -> None:
    channel, manager, config = _terra_channel(bus, tmp_path)
    _save_terra_session(
        manager,
        config,
        sender_id="user-a",
        chat_id="chat-a",
        text="from a",
    )
    _save_terra_session(
        manager,
        config,
        sender_id="user-b",
        chat_id="chat-b",
        text="from b",
    )
    channel._api_tokens["tok-a"] = time.monotonic() + 60
    channel._api_token_identities["tok-a"] = {"sender_id": "user-a", "client_id": "user-a"}

    resp = channel._handle_sessions_list(_ApiReq("/api/sessions", "tok-a"))

    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert [row["key"] for row in body["sessions"]] == ["websocket:chat-a"]
    assert body["sessions"][0]["preview"] == "from a"


def test_terraagent_session_messages_require_matching_token_identity(
    bus: MagicMock,
    tmp_path: Path,
) -> None:
    channel, manager, config = _terra_channel(bus, tmp_path)
    _save_terra_session(
        manager,
        config,
        sender_id="user-a",
        chat_id="shared-chat",
        text="from a",
    )
    _save_terra_session(
        manager,
        config,
        sender_id="user-b",
        chat_id="shared-chat",
        text="from b",
    )
    channel._api_tokens["tok-b"] = time.monotonic() + 60
    channel._api_token_identities["tok-b"] = {"sender_id": "user-b", "client_id": "user-b"}

    resp = channel._handle_session_messages(
        _ApiReq("/api/sessions/websocket:shared-chat/messages", "tok-b"),
        "websocket:shared-chat",
    )

    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["key"] == "websocket:shared-chat"
    assert body["messages"][0]["content"] == "from b"


def test_terraagent_webui_thread_uses_sender_scoped_key(
    bus: MagicMock,
    tmp_path: Path,
) -> None:
    channel, _manager, _config = _terra_channel(bus, tmp_path)
    channel._api_tokens["tok-a"] = time.monotonic() + 60
    channel._api_token_identities["tok-a"] = {"sender_id": "user-a", "client_id": "user-a"}
    channel._api_tokens["tok-b"] = time.monotonic() + 60
    channel._api_token_identities["tok-b"] = {"sender_id": "user-b", "client_id": "user-b"}
    channel._try_append_webui_transcript(
        "same-chat",
        {"event": "user", "chat_id": "same-chat", "text": "from a"},
        sender_id="user-a",
    )
    channel._try_append_webui_transcript(
        "same-chat",
        {"event": "user", "chat_id": "same-chat", "text": "from b"},
        sender_id="user-b",
    )

    resp = channel._handle_webui_thread_get(
        _ApiReq("/api/sessions/websocket:same-chat/webui-thread", "tok-b"),
        "websocket:same-chat",
    )

    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert [message["content"] for message in body["messages"]] == ["from b"]


class _FakeConn:
    """Minimal connection stub with a configurable remote_address."""

    def __init__(self, remote_address: tuple[str, int]):
        self.remote_address = remote_address

    def respond(self, status: int, body: str) -> Any:
        from websockets.http11 import Response

        return Response(status=status, body=body.encode())


class _FakeReq:
    """Minimal request stub with configurable headers."""

    def __init__(self, headers: dict[str, str] | None = None):
        self.headers = headers or {}


_REMOTE = _FakeConn(("192.168.1.5", 12345))
_LOCAL = _FakeConn(("127.0.0.1", 12345))
_NO_HEADERS = _FakeReq()


def test_standalone_compose_config_accepts_proxy_bootstrap(bus: MagicMock) -> None:
    """The production Compose topology delegates login auth to its upstream proxy."""
    channel = _ch(
        bus,
        host="0.0.0.0",
        websocketRequiresToken=True,
    )

    resp = channel._handle_bootstrap(
        _REMOTE,
        _FakeReq({"X-TerraAgent-Sender-Id": "compose-user"}),
    )

    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["token"].startswith("tawt_")
    assert channel._authorize_websocket_handshake(
        _REMOTE,
        {"sender_id": ["compose-user"], "token": [body["token"]]},
    ) is None


def test_wildcard_host_with_token_is_valid(bus: MagicMock) -> None:
    channel = _ch(bus, host="0.0.0.0", token="my-token")
    assert channel.config.host == "0.0.0.0"


def test_wildcard_host_with_secret_is_valid(bus: MagicMock) -> None:
    channel = _ch(bus, host="0.0.0.0", tokenIssueSecret="s3cret")
    assert channel.config.host == "0.0.0.0"


def test_standalone_wildcard_ipv6_without_configured_secret_is_valid(bus: MagicMock) -> None:
    channel = _ch(bus, host="::")
    assert channel.config.host == "::"


def test_wildcard_ipv6_with_secret_is_valid(bus: MagicMock) -> None:
    channel = _ch(bus, host="::", tokenIssueSecret="s3cret")
    resp = channel._handle_bootstrap(
        _REMOTE, _FakeReq({"X-TerraAgent-Auth": "s3cret"})
    )
    assert resp.status_code == 200


def test_bootstrap_accepts_static_token_as_secret(bus: MagicMock) -> None:
    """When only token (not token_issue_secret) is set, bootstrap accepts it."""
    channel = _ch(bus, host="0.0.0.0", token="static-tok")
    resp = channel._handle_bootstrap(
        _REMOTE, _FakeReq({"Authorization": "Bearer static-tok"})
    )
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["token"].startswith("tawt_")


def test_localhost_without_auth_is_valid(bus: MagicMock) -> None:
    channel = _ch(bus, host="127.0.0.1")
    resp = channel._handle_bootstrap(_LOCAL, _NO_HEADERS)
    assert resp.status_code == 200


def test_bootstrap_prefers_runtime_model_name(bus: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "terraagent.channels.websocket._default_model_name_from_config",
        lambda: "from-disk",
    )
    channel = _ch(bus, host="127.0.0.1", runtime_model_name=lambda: "  live/model  ")
    resp = channel._handle_bootstrap(_LOCAL, _NO_HEADERS)
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["model_name"] == "live/model"


def test_bootstrap_falls_back_when_runtime_returns_empty(bus: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "terraagent.channels.websocket._default_model_name_from_config",
        lambda: "from-disk",
    )
    channel = _ch(bus, host="127.0.0.1", runtime_model_name=lambda: "   ")
    resp = channel._handle_bootstrap(_LOCAL, _NO_HEADERS)
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["model_name"] == "from-disk"


def test_bootstrap_falls_back_when_runtime_raises(bus: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "terraagent.channels.websocket._default_model_name_from_config",
        lambda: "from-disk",
    )

    def boom():
        raise RuntimeError("resolver failed")

    channel = _ch(bus, host="127.0.0.1", runtime_model_name=boom)
    resp = channel._handle_bootstrap(_LOCAL, _NO_HEADERS)
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["model_name"] == "from-disk"


def test_bootstrap_rejects_wrong_secret(bus: MagicMock) -> None:
    channel = _ch(bus, host="0.0.0.0", tokenIssueSecret="correct")
    resp = channel._handle_bootstrap(
        _REMOTE, _FakeReq({"Authorization": "Bearer wrong"})
    )
    assert resp.status_code == 401


def test_bootstrap_accepts_remote_with_valid_secret(bus: MagicMock) -> None:
    channel = _ch(bus, host="0.0.0.0", tokenIssueSecret="s3cret")
    resp = channel._handle_bootstrap(
        _REMOTE, _FakeReq({"Authorization": "Bearer s3cret"})
    )
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["token"].startswith("tawt_")


def test_bootstrap_accepts_x_terraagent_auth_header(bus: MagicMock) -> None:
    channel = _ch(bus, host="0.0.0.0", tokenIssueSecret="s3cret")
    resp = channel._handle_bootstrap(
        _REMOTE, _FakeReq({"X-TerraAgent-Auth": "s3cret"})
    )
    assert resp.status_code == 200


def test_bootstrap_secret_also_enforced_on_localhost(bus: MagicMock) -> None:
    """When secret is set, even localhost must provide it (reverse-proxy safety)."""
    channel = _ch(bus, host="0.0.0.0", tokenIssueSecret="s3cret")
    resp = channel._handle_bootstrap(_LOCAL, _NO_HEADERS)
    assert resp.status_code == 401
