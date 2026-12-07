"""Tests for the signed ``/api/media/<sig>/<payload>`` route and its replay
integration on ``/api/sessions/<key>/messages``.

The route is the return path for images attached to persisted user turns:
:meth:`WebSocketChannel._sign_session_media_ref` mints URLs during session reads,
and :meth:`WebSocketChannel._handle_media_fetch` serves the bytes back.
These tests cover the two halves end-to-end plus the adversarial edges
(bad signatures, ``..`` traversal, non-existent files, non-image types).
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from terraagent.bus.events import OutboundMessage
from terraagent.channels.websocket import (
    WebSocketChannel,
    _b64url_decode,
    _b64url_encode,
)
from terraagent.config.schema import RuntimeConfig
from terraagent.runtime.context import (
    TerraAgentRunContext,
    bind_terraagent_context,
    reset_terraagent_context,
)
from terraagent.sandbox.client import TerraAgentSandboxClient
from terraagent.session.manager import Session, TerraAgentSessionManager

# PNG magic bytes + a couple of sentinel bytes so we can verify byte-for-byte
# round-trip of the served payload. Stays under mimetype + size limits.
_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x00\x00\x02\x00\x01"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _ch(
    bus: Any,
    *,
    session_manager: TerraAgentSessionManager | None = None,
    port: int,
) -> WebSocketChannel:
    return WebSocketChannel(
        {
            "enabled": True,
            "allowFrom": ["*"],
            "host": "127.0.0.1",
            "port": port,
            "path": "/",
            "websocketRequiresToken": False,
        },
        bus,
        session_manager=session_manager,
    )


@pytest.fixture()
def bus() -> MagicMock:
    b = MagicMock()
    b.publish_inbound = AsyncMock()
    return b


async def _http_get(url: str, headers: dict[str, str] | None = None) -> httpx.Response:
    return await asyncio.to_thread(
        functools.partial(httpx.get, url, headers=headers or {}, timeout=5.0)
    )


def _runtime_config(tmp_path: Path) -> RuntimeConfig:
    return RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )


def _media_context(
    config: RuntimeConfig,
    *,
    chat_id: str,
    sender_id: str = "media-user",
) -> TerraAgentRunContext:
    return TerraAgentRunContext.from_config(
        config,
        sender_id=sender_id,
        chat_id=chat_id,
        session_key=f"websocket:{chat_id}",
    )


def _write_session_media(
    ctx: TerraAgentRunContext,
    rel: str,
    body: bytes,
) -> None:
    TerraAgentSandboxClient(ctx.config).internal_write_bytes_atomic(
        f"{ctx.layout.sandbox_session_root}/{rel}",
        body,
        ctx,
    )


def _sign_session_media(
    channel: WebSocketChannel,
    ctx: TerraAgentRunContext,
    ref: str | Path,
) -> str | None:
    token = bind_terraagent_context(ctx)
    try:
        return channel._sign_session_media_ref(ref)
    finally:
        reset_terraagent_context(token)


# ---------------------------------------------------------------------------
# _sign_session_media_ref: the URL minter
# ---------------------------------------------------------------------------


def test_sign_media_ref_rejects_paths_outside_current_session(
    bus: MagicMock,
    tmp_path: Path,
) -> None:
    """The signer accepts only current-session ``data/`` and ``assets/`` refs."""
    config = _runtime_config(tmp_path)
    ctx = _media_context(config, chat_id="scope")
    channel = _terra_channel(bus, tmp_path)

    rejected = (
        "/etc/passwd",
        "../secrets/cred.txt",
        "assets/../history/agent.jsonl",
        "work/result.png",
        "/workspace/sessions/other-chat/assets/cross-session.png",
    )
    for ref in rejected:
        assert _sign_session_media(channel, ctx, ref) is None


def test_sign_media_path_round_trips_via_hmac(bus: MagicMock, tmp_path: Path) -> None:
    """The signature embeds exactly ``HMAC-SHA256(secret, payload)[:16]``."""
    config = _runtime_config(tmp_path)
    ctx = _media_context(config, chat_id="round-trip")
    _write_session_media(ctx, "assets/a.png", _PNG_BYTES)
    channel = _terra_channel(bus, tmp_path)
    url = _sign_session_media(channel, ctx, "assets/a.png")
    assert url is not None
    assert url.startswith("/api/media/")
    sig, payload = url[len("/api/media/") :].split("/", 1)
    expected = hmac.new(channel._media_secret, payload.encode("ascii"), hashlib.sha256).digest()[
        :16
    ]
    assert _b64url_decode(sig) == expected
    assert _b64url_decode(payload).decode() == "media-user|round-trip|assets/a.png"


# ---------------------------------------------------------------------------
# /api/media/<sig>/<payload>: the serving handler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_media_route_serves_signed_file(bus: MagicMock, tmp_path: Path) -> None:
    """Valid signature + existing file => 200 with correct bytes + MIME."""
    config = _runtime_config(tmp_path)
    ctx = _media_context(config, chat_id="serve")
    _write_session_media(ctx, "assets/round-trip.png", _PNG_BYTES)
    channel = _terra_channel(bus, tmp_path, port=29920)
    url_path = _sign_session_media(channel, ctx, "assets/round-trip.png")
    assert url_path is not None
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        resp = await _http_get(f"http://127.0.0.1:29920{url_path}")
    finally:
        await channel.stop()
        await server_task

    assert resp.status_code == 200
    assert resp.content == _PNG_BYTES
    assert resp.headers["content-type"].startswith("image/png")
    # Immutable cache header lets the browser skip round-trips on replay.
    assert "immutable" in resp.headers.get("cache-control", "")
    # nosniff keeps the browser from second-guessing our Content-Type.
    assert resp.headers.get("x-content-type-options") == "nosniff"


@pytest.mark.asyncio
async def test_media_route_rejects_bad_signature(bus: MagicMock, tmp_path: Path) -> None:
    """A payload re-signed with a different secret must 401.

    Protects against a restart: old URLs baked into a stale tab become
    un-forgeable once ``_media_secret`` regenerates.
    """
    config = _runtime_config(tmp_path)
    ctx = _media_context(config, chat_id="bad-signature")
    _write_session_media(ctx, "assets/f.png", _PNG_BYTES)
    channel = _terra_channel(bus, tmp_path, port=29921)
    good = _sign_session_media(channel, ctx, "assets/f.png")
    assert good is not None
    _, payload = good[len("/api/media/") :].split("/", 1)
    # Forge a sig with a *different* secret.
    forged_mac = hmac.new(b"\x00" * 32, payload.encode("ascii"), hashlib.sha256).digest()[:16]
    forged = f"/api/media/{_b64url_encode(forged_mac)}/{payload}"

    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        resp = await _http_get(f"http://127.0.0.1:29921{forged}")
    finally:
        await channel.stop()
        await server_task
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_media_route_rejects_path_traversal_payload(bus: MagicMock, tmp_path: Path) -> None:
    """Even a validly-signed ``..`` payload must not escape the media root.

    The signer never *emits* such payloads, but an attacker who somehow
    obtained the secret (or the channel was misconfigured) must still be
    stopped by the resolve()+relative_to() guard in the serving path.
    """
    channel = _terra_channel(bus, tmp_path, port=29922)
    # Hand-craft a traversal payload the legitimate signer would refuse.
    payload = _b64url_encode(b"media-user|traversal|assets/../history/agent.jsonl")
    mac = hmac.new(channel._media_secret, payload.encode("ascii"), hashlib.sha256).digest()[:16]
    url = f"/api/media/{_b64url_encode(mac)}/{payload}"

    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        resp = await _http_get(f"http://127.0.0.1:29922{url}")
    finally:
        await channel.stop()
        await server_task
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_media_route_404s_missing_file(bus: MagicMock, tmp_path: Path) -> None:
    """A signed URL for a file that no longer exists degrades to 404 so the
    client can fall back to the placeholder tile instead of breaking."""
    config = _runtime_config(tmp_path)
    ctx = _media_context(config, chat_id="missing")
    channel = _terra_channel(bus, tmp_path, port=29923)
    url_path = _sign_session_media(channel, ctx, "assets/gone.png")
    assert url_path is not None
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        resp = await _http_get(f"http://127.0.0.1:29923{url_path}")
    finally:
        await channel.stop()
        await server_task
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_media_route_degrades_non_image_to_octet_stream(
    bus: MagicMock, tmp_path: Path
) -> None:
    """A non-image extension must not be served as its native MIME.

    Defence-in-depth: if media_dir ever contained (say) an HTML file, we
    do not want the browser to render it as HTML via the signed route.
    """
    config = _runtime_config(tmp_path)
    ctx = _media_context(config, chat_id="mime")
    _write_session_media(ctx, "assets/scary.html", b"<script>alert(1)</script>")
    channel = _terra_channel(bus, tmp_path, port=29924)
    url = _sign_session_media(channel, ctx, "assets/scary.html")
    assert url is not None
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        resp = await _http_get(f"http://127.0.0.1:29924{url}")
    finally:
        await channel.stop()
        await server_task
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/octet-stream")
    # nosniff is the actual defence when we downgrade to octet-stream:
    # without it the browser might still sniff the bytes as HTML.
    assert resp.headers.get("x-content-type-options") == "nosniff"


# ---------------------------------------------------------------------------
# /api/sessions/<key>/messages: media_urls hydration on session read
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _rewrite_inline_session_media: inline markdown image refs -> signed URLs
# ---------------------------------------------------------------------------


def _terra_channel(bus: MagicMock, tmp_path: Path, port: int = 0) -> WebSocketChannel:
    manager = TerraAgentSessionManager(_runtime_config(tmp_path))
    return WebSocketChannel(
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


def test_rewrite_inline_session_media_signs_session_refs(bus: MagicMock, tmp_path: Path) -> None:
    """Inline ``assets/``/``data/`` (and sandbox-absolute) refs become signed
    ``/api/media`` URLs; http(s) and unrelated refs are left untouched."""
    channel = _terra_channel(bus, tmp_path)
    config = RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )
    ctx = TerraAgentRunContext.from_config(
        config,
        sender_id="abc123",
        chat_id="chat-1",
        session_key="websocket:chat-1",
    )
    token = bind_terraagent_context(ctx)
    try:
        text = (
            "Title\n\n"
            "![image](assets/license_1_img1.png)\n\n"
            "Body paragraph.\n\n"
            "![image](data/input.png)\n\n"
            f"![image]({ctx.layout.sandbox_session_root}/assets/abs.png)\n\n"
            "![ext](https://example.com/x.png)\n\n"
            "![miss](work/scratch.png)"
        )
        out = channel._rewrite_inline_session_media(text)
    finally:
        reset_terraagent_context(token)

    # Session-relative refs rewritten to signed URLs.
    assert "(assets/license_1_img1.png)" not in out
    assert "(data/input.png)" not in out
    assert out.count("/api/media/") == 3
    # External and out-of-scope refs untouched.
    assert "(https://example.com/x.png)" in out
    assert "(work/scratch.png)" in out
    # Markdown image prefix preserved.
    assert "![image](/api/media/" in out


def test_rewrite_inline_session_media_noop_without_context(bus: MagicMock, tmp_path: Path) -> None:
    """With no TerraAgent context bound, text passes through unchanged."""
    channel = _terra_channel(bus, tmp_path)
    text = "![image](assets/a.png)"
    assert channel._rewrite_inline_session_media(text) == text


def test_replay_resigns_legacy_url_after_process_restart(bus: MagicMock, tmp_path: Path) -> None:
    config = RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )
    ctx = TerraAgentRunContext.from_config(
        config,
        sender_id="abc123",
        chat_id="chat-legacy",
        session_key="websocket:chat-legacy",
    )
    _write_session_media(ctx, "assets/legacy.png", _PNG_BYTES)
    old_channel = _terra_channel(bus, tmp_path)
    new_channel = _terra_channel(bus, tmp_path)

    token = bind_terraagent_context(ctx)
    try:
        old_url = old_channel._sign_session_media_rel(ctx, "assets/legacy.png")
        rewritten = new_channel._rewrite_replayed_assistant_text(f"![legacy]({old_url})")
        hydrated = new_channel._augment_transcript_assistant_media(
            {
                "media_urls": [
                    {"url": old_url, "name": "legacy.png"},
                ]
            }
        )
        stable_hydrated = new_channel._augment_transcript_assistant_media(
            {
                "media_refs": [
                    {
                        "scope": "session",
                        "path": "assets/legacy.png",
                        "name": "legacy.png",
                    }
                ]
            }
        )
    finally:
        reset_terraagent_context(token)

    new_url = rewritten.removeprefix("![legacy](").removesuffix(")")
    assert new_url.startswith("/api/media/")
    assert new_url != old_url
    assert hydrated == [{"kind": "image", "url": new_url, "name": "legacy.png"}]
    assert stable_hydrated == hydrated
    old_sig, old_payload = old_url[len("/api/media/") :].split("/", 1)
    new_sig, new_payload = new_url[len("/api/media/") :].split("/", 1)
    with patch.object(new_channel, "_terraagent_config", return_value=config):
        assert new_channel._handle_media_fetch(old_sig, old_payload).status_code == 401
        response = new_channel._handle_media_fetch(new_sig, new_payload)
    assert response.status_code == 200
    assert response.body == _PNG_BYTES


def test_replay_refuses_legacy_urls_outside_current_session(bus: MagicMock, tmp_path: Path) -> None:
    config = RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )
    ctx = TerraAgentRunContext.from_config(
        config,
        sender_id="abc123",
        chat_id="chat-safe",
        session_key="websocket:chat-safe",
    )
    channel = _terra_channel(bus, tmp_path)

    def legacy_url(payload_text: str) -> str:
        payload = _b64url_encode(payload_text.encode("utf-8"))
        return f"/api/media/{_b64url_encode(b'x' * 16)}/{payload}"

    rejected = [
        legacy_url("other-user|chat-safe|assets/a.png"),
        legacy_url("abc123|other-chat|assets/a.png"),
        legacy_url("abc123|chat-safe|assets/../history/agent.jsonl"),
        legacy_url("abc123|chat-safe|work/a.png"),
        "/api/media/not-base64!/payload",
    ]
    token = bind_terraagent_context(ctx)
    try:
        for old_url in rejected:
            original = f"![blocked]({old_url})"
            assert channel._rewrite_replayed_assistant_text(original) == original
    finally:
        reset_terraagent_context(token)


@pytest.mark.asyncio
async def test_complete_message_persists_stable_inline_ref(bus: MagicMock, tmp_path: Path) -> None:
    channel = _terra_channel(bus, tmp_path)
    config = RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )
    chat_id = "chat-complete"
    channel._subs[chat_id] = {object()}
    message = OutboundMessage(
        channel="websocket",
        chat_id=chat_id,
        content="Result: ![map](assets/map.png)",
        metadata={"sender_id": "abc123"},
    )

    with (
        patch.object(channel, "_terraagent_config", return_value=config),
        patch.object(channel, "_try_append_webui_transcript") as append_transcript,
        patch.object(channel, "_safe_send_to", new=AsyncMock()) as safe_send,
    ):
        await channel.send(message)

    wire = json.loads(safe_send.call_args.args[1])
    persisted = append_transcript.call_args.args[1]
    assert "/api/media/" in wire["text"]
    assert "assets/map.png" not in wire["text"]
    assert persisted["text"] == "Result: ![map](assets/map.png)"
    assert "/api/media/" not in persisted["text"]


# ---------------------------------------------------------------------------
# _split_flushable_inline: hold a half-formed ``![..](..)`` until it closes
# ---------------------------------------------------------------------------


def test_split_flushable_inline_holds_open_image_ref(bus: MagicMock, tmp_path: Path) -> None:
    """A trailing, not-yet-closed ``![`` is held back so the next delta can
    finish it before we rewrite; everything before it flushes immediately."""
    channel = _terra_channel(bus, tmp_path)
    assert channel._split_flushable_inline("abc ![a](x") == ("abc ", "![a](x")
    assert channel._split_flushable_inline("abc ![") == ("abc ", "![")
    assert channel._split_flushable_inline("abc ![alt]") == ("abc ", "![alt]")
    assert channel._split_flushable_inline("abc ![alt](") == ("abc ", "![alt](")


def test_split_flushable_inline_flushes_closed_or_plain(bus: MagicMock, tmp_path: Path) -> None:
    """Plain prose and a fully-closed last image ref flush in full."""
    channel = _terra_channel(bus, tmp_path)
    assert channel._split_flushable_inline("plain text only") == (
        "plain text only",
        "",
    )
    assert channel._split_flushable_inline("![a](assets/a.png) tail") == (
        "![a](assets/a.png) tail",
        "",
    )
    # An earlier closed ref plus a trailing open one: flush up to the open ![.
    assert channel._split_flushable_inline("![a](assets/a.png) ![b](y") == (
        "![a](assets/a.png) ",
        "![b](y",
    )


def _drain_delta_texts(safe_send: AsyncMock) -> tuple[str, list[str]]:
    """Return (joined delta text, list of event names) from captured frames."""
    joined: list[str] = []
    events: list[str] = []
    for call in safe_send.call_args_list:
        raw = call.args[1]
        body = json.loads(raw)
        events.append(body["event"])
        if body["event"] == "delta":
            joined.append(body["text"])
    return "".join(joined), events


@pytest.mark.asyncio
async def test_send_delta_rewrites_inline_image_across_frames(
    bus: MagicMock, tmp_path: Path
) -> None:
    """A ``![..](assets/..)`` split across two deltas is buffered, then on
    completion rewritten to a signed ``/api/media`` URL; plain prose streams
    through immediately and ``_stream_end`` flushes any remainder."""
    channel = _terra_channel(bus, tmp_path)
    config = RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )
    meta = {"sender_id": "abc123", "_stream_id": "s1"}
    chat_id = "chat-1"
    channel._subs[chat_id] = {object()}

    with (
        patch.object(channel, "_terraagent_config", return_value=config),
        patch.object(channel, "_try_append_webui_transcript") as append_transcript,
        patch.object(channel, "_safe_send_to", new=AsyncMock()) as safe_send,
    ):
        await channel.send_delta(chat_id, "intro ![ima", meta)
        await channel.send_delta(chat_id, "ge](assets/license_1_img3.png) after", meta)
        await channel.send_delta(chat_id, "", {**meta, "_stream_end": True})

    joined, events = _drain_delta_texts(safe_send)
    # The split image ref is reassembled and signed.
    assert "assets/license_1_img3.png" not in joined
    assert "/api/media/" in joined
    # Surrounding prose is preserved in order.
    assert joined.startswith("intro ")
    assert joined.endswith(" after")
    # Stream terminates with a stream_end frame.
    assert events[-1] == "stream_end"
    persisted = "".join(
        call.args[1].get("text", "")
        for call in append_transcript.call_args_list
        if call.args[1].get("event") == "delta"
    )
    assert "![image](assets/license_1_img3.png)" in persisted
    assert "/api/media/" not in persisted


@pytest.mark.asyncio
async def test_send_delta_streams_plain_prose_immediately(bus: MagicMock, tmp_path: Path) -> None:
    """Prose without an open image ref is emitted in the same frame, unbuffered."""
    channel = _terra_channel(bus, tmp_path)
    config = RuntimeConfig(
        data_root=str(tmp_path / "TerraAgent"),
        sandbox_runner_mode="local",
    )
    meta = {"sender_id": "abc123", "_stream_id": "s2"}
    chat_id = "chat-2"
    channel._subs[chat_id] = {object()}

    with (
        patch.object(channel, "_terraagent_config", return_value=config),
        patch.object(channel, "_try_append_webui_transcript"),
        patch.object(channel, "_safe_send_to", new=AsyncMock()) as safe_send,
    ):
        await channel.send_delta(chat_id, "hello world", meta)

    joined, events = _drain_delta_texts(safe_send)
    assert joined == "hello world"
    assert events == ["delta"]


@pytest.mark.asyncio
async def test_session_messages_exposes_signed_media_urls(bus: MagicMock, tmp_path: Path) -> None:
    """The read path must map persisted ``media`` paths onto signed URLs
    and strip the raw path — the client never learns the server's layout."""
    config = _runtime_config(tmp_path)
    ctx = _media_context(config, chat_id="media-hydrate")
    _write_session_media(ctx, "data/u.png", _PNG_BYTES)
    sm = TerraAgentSessionManager(config)
    sess = Session(key="websocket:media-hydrate")
    sess.add_message("user", "look at this", media=["data/u.png"])
    sess.add_message("assistant", "nice")
    ctx_token = bind_terraagent_context(ctx)
    try:
        sm.save(sess)
    finally:
        reset_terraagent_context(ctx_token)

    channel = _ch(bus, session_manager=sm, port=29925)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        boot = await _http_get(
            "http://127.0.0.1:29925/webui/bootstrap",
            headers={"X-TerraAgent-Sender-Id": ctx.sender_id},
        )
        token = boot.json()["token"]
        auth = {"Authorization": f"Bearer {token}"}
        resp = await _http_get(
            "http://127.0.0.1:29925/api/sessions/websocket:media-hydrate/messages",
            headers=auth,
        )
        body = resp.json()
        # The signed URL round-trips end-to-end: fetching it yields the same bytes.
        user_msg = next(m for m in body["messages"] if m["role"] == "user")
        urls = user_msg["media_urls"]
        assert isinstance(urls, list) and len(urls) == 1
        assert urls[0]["name"] == "u.png"
        assert urls[0]["url"].startswith("/api/media/")
        # Raw paths must not leak to the wire.
        assert "media" not in user_msg

        # And the URL actually works through sandbox-runner.
        fetched = await _http_get(f"http://127.0.0.1:29925{urls[0]['url']}")
        assert fetched.status_code == 200
        assert fetched.content == _PNG_BYTES
    finally:
        await channel.stop()
        await server_task


@pytest.mark.asyncio
async def test_session_messages_skips_vanished_media(bus: MagicMock, tmp_path: Path) -> None:
    """A missing sandbox media ref remains scoped and returns 404 on fetch."""
    config = _runtime_config(tmp_path)
    ctx = _media_context(config, chat_id="vanished")
    sm = TerraAgentSessionManager(config)
    sess = Session(key="websocket:vanished")
    sess.add_message("user", "missing pic", media=["data/absent.png"])
    ctx_token = bind_terraagent_context(ctx)
    try:
        sm.save(sess)
    finally:
        reset_terraagent_context(ctx_token)

    channel = _ch(bus, session_manager=sm, port=29926)
    server_task = asyncio.create_task(channel.start())
    await asyncio.sleep(0.3)
    try:
        boot = await _http_get(
            "http://127.0.0.1:29926/webui/bootstrap",
            headers={"X-TerraAgent-Sender-Id": ctx.sender_id},
        )
        token = boot.json()["token"]
        resp = await _http_get(
            "http://127.0.0.1:29926/api/sessions/websocket:vanished/messages",
            headers={"Authorization": f"Bearer {token}"},
        )
        user_msg = next(m for m in resp.json()["messages"] if m["role"] == "user")
        # Signing is metadata-only; fetching is where absence becomes a 404.
        urls = user_msg.get("media_urls") or []
        assert len(urls) == 1
        fetched = await _http_get(f"http://127.0.0.1:29926{urls[0]['url']}")
        assert fetched.status_code == 404
        assert "media" not in user_msg
    finally:
        await channel.stop()
        await server_task
