"""WebSocket server channel: terraagent acts as a WebSocket server and serves connected clients."""

from __future__ import annotations

import asyncio
import base64
import binascii
import email.utils
import hashlib
import hmac
import http
import json
import mimetypes
import posixpath
import re
import secrets
import ssl
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import parse_qs, unquote, urlparse

from loguru import logger
from pydantic import Field, field_validator, model_validator
from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request as WsRequest
from websockets.http11 import Response

from terraagent.bus.events import OUTBOUND_META_AGENT_UI, OutboundMessage
from terraagent.bus.queue import MessageBus
from terraagent.channels.base import BaseChannel
from terraagent.command.builtin import builtin_command_palette
from terraagent.config.schema import Base
from terraagent.session.goal_state import goal_state_ws_blob
from terraagent.utils.helpers import safe_filename
from terraagent.utils.subagent_channel_display import scrub_subagent_messages_for_channel
from terraagent.utils.webui_turn_helpers import websocket_turn_wall_started_at

if TYPE_CHECKING:
    from terraagent.session.manager import TerraAgentSessionManager


def _strip_trailing_slash(path: str) -> str:
    if len(path) > 1 and path.endswith("/"):
        return path.rstrip("/")
    return path or "/"


def _normalize_config_path(path: str) -> str:
    return _strip_trailing_slash(path)


class WebSocketConfig(Base):
    """WebSocket server channel configuration.

    Clients connect with URLs like ``ws://{host}:{port}{path}?client_id=...&token=...``.
    - TerraAgent mode uses ``sender_id`` as the sole identity (required at handshake);
      ``client_id`` is ignored and not echoed.
    - ``client_id`` (non-TerraAgent only): Used for ``allow_from`` authorization;
      if omitted, a value is generated and logged.
    - ``token``: If non-empty, the ``token`` query param may match this static secret; short-lived tokens
      from ``token_issue_path`` are also accepted.
    - ``token_issue_path``: If non-empty, **GET** (HTTP/1.1) to this path returns JSON
      ``{"token": "...", "expires_in": <seconds>}``; use ``?token=...`` when opening the WebSocket.
      Must differ from ``path`` (the WS upgrade path). If the client runs in the **same process** as
      terraagent and shares the asyncio loop, use a thread or async HTTP client for GET—do not call
      blocking ``urllib`` or synchronous ``httpx`` from inside a coroutine.
    - ``token_issue_secret``: If non-empty, token requests must send ``Authorization: Bearer <secret>`` or
      ``X-TerraAgent-Auth: <secret>``.
    - ``websocket_requires_token``: If True, the handshake must include a valid token (static or issued and not expired).
    - Each connection has its own session: a unique ``chat_id`` maps to the agent session internally.
    - ``media`` field in outbound messages contains local filesystem paths; remote clients need a
      shared filesystem or an HTTP file server to access these files.
    """

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8765
    path: str = "/"
    token: str = ""
    token_issue_path: str = ""
    token_issue_secret: str = ""
    token_ttl_s: int = Field(default=300, ge=30, le=86_400)
    websocket_requires_token: bool = True
    allow_from: list[str] = Field(default_factory=lambda: ["*"])
    streaming: bool = True
    # Default 36 MB, upper 40 MB: supports up to 4 images at ~6 MB each after
    # client-side Worker normalization (see webui Composer). 4 × 6 MB × 1.37
    # (base64 overhead) + envelope framing stays under 36 MB; the 40 MB ceiling
    # leaves a small margin for sender slop without opening a DoS avenue.
    max_message_bytes: int = Field(default=37_748_736, ge=1024, le=41_943_040)
    ping_interval_s: float = Field(default=20.0, ge=5.0, le=300.0)
    ping_timeout_s: float = Field(default=20.0, ge=5.0, le=300.0)
    ssl_certfile: str = ""
    ssl_keyfile: str = ""

    @field_validator("path")
    @classmethod
    def path_must_start_with_slash(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError('path must start with "/"')
        return _normalize_config_path(value)

    @field_validator("token_issue_path")
    @classmethod
    def token_issue_path_format(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        if not value.startswith("/"):
            raise ValueError('token_issue_path must start with "/"')
        return _normalize_config_path(value)

    @model_validator(mode="after")
    def token_issue_path_differs_from_ws_path(self) -> Self:
        if not self.token_issue_path:
            return self
        if _normalize_config_path(self.token_issue_path) == _normalize_config_path(self.path):
            raise ValueError("token_issue_path must differ from path (the WebSocket upgrade path)")
        return self

def _http_json_response(data: dict[str, Any], *, status: int = 200) -> Response:
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    headers = Headers(
        [
            ("Date", email.utils.formatdate(usegmt=True)),
            ("Connection", "close"),
            ("Content-Length", str(len(body))),
            ("Content-Type", "application/json; charset=utf-8"),
        ]
    )
    reason = http.HTTPStatus(status).phrase
    return Response(status, reason, headers, body)


def publish_runtime_model_update(
    bus: MessageBus,
    model: str,
    model_preset: str | None,
) -> None:
    """Enqueue a runtime model snapshot for websocket subscribers (fan-out in-channel)."""
    bus.outbound.put_nowait(
        OutboundMessage(
            channel="websocket",
            chat_id="*",
            content="",
            metadata={
                "_runtime_model_updated": True,
                "model": model,
                "model_preset": model_preset,
            },
        )
    )


def _default_model_name_from_config() -> str | None:
    """Resolved model string from on-disk config (bootstrap fallback)."""
    try:
        from terraagent.config.loader import load_config

        model = load_config().resolve_preset().model.strip()
        return model or None
    except Exception as e:
        logger.debug("bootstrap model_name could not load from config: {}", e)
        return None


def _resolve_bootstrap_model_name(
    runtime_name: Callable[[], str | None] | None,
) -> str | None:
    """Prefer an in-process resolver (e.g. TerraAgentLoop); else config-derived default."""
    if runtime_name is not None:
        try:
            raw = runtime_name()
        except Exception as e:
            logger.debug("bootstrap runtime model resolver failed: {}", e)
        else:
            if isinstance(raw, str):
                stripped = raw.strip()
                if stripped:
                    return stripped
    return _default_model_name_from_config()


def _parse_request_path(path_with_query: str) -> tuple[str, dict[str, list[str]]]:
    """Parse normalized path and query parameters in one pass."""
    parsed = urlparse("ws://x" + path_with_query)
    path = _strip_trailing_slash(parsed.path or "/")
    return path, parse_qs(parsed.query, keep_blank_values=True)


def _normalize_http_path(path_with_query: str) -> str:
    """Return the path component (no query string), with trailing slash normalized (root stays ``/``)."""
    return _parse_request_path(path_with_query)[0]


def _parse_query(path_with_query: str) -> dict[str, list[str]]:
    return _parse_request_path(path_with_query)[1]


def _query_first(query: dict[str, list[str]], key: str) -> str | None:
    """Return the first value for *key*, or None."""
    values = query.get(key)
    return values[0] if values else None


def _mask_secret_hint(secret: str | None) -> str | None:
    if not secret:
        return None
    if len(secret) <= 8:
        return "••••"
    return f"{secret[:4]}••••{secret[-4:]}"


def _provider_requires_api_key(spec: Any) -> bool:
    if spec.backend == "azure_openai":
        return True
    if spec.is_local or spec.is_direct:
        return False
    return True


def _provider_configured_for_settings(spec: Any, provider_config: Any) -> bool:
    if _provider_requires_api_key(spec):
        return bool(provider_config.api_key)
    return bool(
        provider_config.api_key
        or provider_config.api_base
        or getattr(provider_config, "region", None)
        or getattr(provider_config, "profile", None)
    )


_WEB_SEARCH_PROVIDER_OPTIONS: tuple[dict[str, str], ...] = (
    {"name": "duckduckgo", "label": "DuckDuckGo", "credential": "none"},
    {"name": "brave", "label": "Brave Search", "credential": "api_key"},
    {"name": "tavily", "label": "Tavily", "credential": "api_key"},
    {"name": "searxng", "label": "SearXNG", "credential": "base_url"},
    {"name": "jina", "label": "Jina", "credential": "api_key"},
    {"name": "kagi", "label": "Kagi", "credential": "api_key"},
    {"name": "olostep", "label": "Olostep", "credential": "api_key"},
)
_WEB_SEARCH_PROVIDER_BY_NAME = {
    provider["name"]: provider for provider in _WEB_SEARCH_PROVIDER_OPTIONS
}


def _parse_inbound_payload(raw: str) -> str | None:
    """Parse a client frame into text; return None for empty or unrecognized content."""
    text = raw.strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return text
        if isinstance(data, dict):
            for key in ("content", "text", "message"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value
            return None
        return None
    return text


# Accept UUIDs and short scoped keys like "unified:default". Keeps the capability
# namespace small enough to rule out path traversal / quote injection tricks.
_CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_:-]{1,64}$")


def _is_valid_chat_id(value: Any) -> bool:
    return isinstance(value, str) and _CHAT_ID_RE.match(value) is not None


def _parse_envelope(raw: str) -> dict[str, Any] | None:
    """Return a typed envelope dict if the frame is a new-style JSON envelope, else None.

    A frame qualifies when it parses as a JSON object with a string ``type`` field.
    Legacy frames (plain text, or ``{"content": ...}`` without ``type``) return None;
    callers should fall back to :func:`_parse_inbound_payload` for those.
    """
    text = raw.strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    t = data.get("type")
    if not isinstance(t, str):
        return None
    return data


# Per-message media limits. The server-side guard is a touch looser than the
# client's ``Worker`` normalization target (6 MB) — tolerate client slop, but
# still cap total ingress at ``_MAX_IMAGES_PER_MESSAGE * _MAX_IMAGE_BYTES``
# which fits comfortably inside ``max_message_bytes``.
# Markdown inline image: capture the ``![alt]`` prefix and the ``(target)`` path
# so outbound delivery can rewrite session-relative targets to signed media URLs.
_INLINE_MD_IMAGE_RE = re.compile(r"(?P<prefix>!\[[^\]]*\])\((?P<target>[^)]+)\)")
_SIGNED_MEDIA_URL_RE = re.compile(
    r"^/api/media/(?P<sig>[A-Za-z0-9_-]+)/(?P<payload>[A-Za-z0-9_-]+)$"
)

_MAX_IMAGES_PER_MESSAGE = 4
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_MAX_VIDEOS_PER_MESSAGE = 1
_MAX_VIDEO_BYTES = 20 * 1024 * 1024

# Image MIME whitelist — matches the Composer's ``accept`` list. SVG is
# explicitly excluded to avoid the XSS surface inside embedded scripts.
_IMAGE_MIME_ALLOWED: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
    }
)

_VIDEO_MIME_ALLOWED: frozenset[str] = frozenset(
    {
        "video/mp4",
        "video/webm",
        "video/quicktime",
    }
)

_UPLOAD_MIME_ALLOWED: frozenset[str] = _IMAGE_MIME_ALLOWED | _VIDEO_MIME_ALLOWED

_DATA_URL_MIME_RE = re.compile(r"^data:([^;]+);base64,", re.DOTALL)


def _extract_data_url_mime(url: str) -> str | None:
    """Return the MIME type of a ``data:<mime>;base64,...`` URL, else ``None``."""
    if not isinstance(url, str):
        return None
    m = _DATA_URL_MIME_RE.match(url)
    if not m:
        return None
    return m.group(1).strip().lower() or None


# Static files under web dist; must not fall back to index.html when missing.
_STATIC_ASSET_SUFFIXES = frozenset(
    {".ico", ".png", ".webp", ".svg", ".jpg", ".jpeg", ".gif", ".woff", ".woff2"}
)

# Matches the legacy chat-id pattern but allows file-system-safe stems too,
# so the API can address sessions whose keys came from non-WebSocket channels.
_API_KEY_RE = re.compile(r"^[A-Za-z0-9_:.-]{1,128}$")
_IDENTITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _decode_api_key(raw_key: str) -> str | None:
    """Decode a percent-encoded API path segment, then validate the result."""
    key = unquote(raw_key)
    if _API_KEY_RE.match(key) is None:
        return None
    return key


def _clean_identity(value: Any) -> str | None:
    """Return a TerraAgent-safe identity component, or None when invalid."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 128:
        cleaned = cleaned[:128]
    return cleaned if _IDENTITY_RE.match(cleaned) is not None else None


def _handshake_sender_id(query: dict[str, list[str]]) -> str | None:
    """Resolve upstream user identity from WS handshake query (``sender_id`` only)."""
    raw = _query_first(query, "sender_id")
    if not raw:
        return None
    return _clean_identity(raw.strip())


def _http_response(
    body: bytes,
    *,
    status: int = 200,
    content_type: str = "text/plain; charset=utf-8",
    extra_headers: list[tuple[str, str]] | None = None,
) -> Response:
    headers = [
        ("Date", email.utils.formatdate(usegmt=True)),
        ("Connection", "close"),
        ("Content-Length", str(len(body))),
        ("Content-Type", content_type),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    reason = http.HTTPStatus(status).phrase
    return Response(status, reason, Headers(headers), body)


def _http_error(status: int, message: str | None = None) -> Response:
    body = (message or http.HTTPStatus(status).phrase).encode("utf-8")
    return _http_response(body, status=status)


def _bearer_token(headers: Any) -> str | None:
    """Pull a Bearer token out of standard or query-style headers."""
    auth = headers.get("Authorization") or headers.get("authorization")
    if auth and auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return None


def _is_websocket_upgrade(request: WsRequest) -> bool:
    """Detect an actual WS upgrade; plain HTTP GETs to the same path should fall through."""
    upgrade = request.headers.get("Upgrade") or request.headers.get("upgrade")
    connection = request.headers.get("Connection") or request.headers.get("connection")
    if not upgrade or "websocket" not in upgrade.lower():
        return False
    if not connection or "upgrade" not in connection.lower():
        return False
    return True


def _b64url_encode(data: bytes) -> str:
    """URL-safe base64 without padding — compact + friendly in URL paths."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    """Reverse of :func:`_b64url_encode`; caller handles ``ValueError``."""
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


# Allowed MIME types we actually serve from the media endpoint. Anything
# outside this set is degraded to ``application/octet-stream`` so an
# attacker who somehow gets a signed URL for an unexpected file type can't
# trick the browser into sniffing executable content.
_MEDIA_ALLOWED_MIMES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "video/mp4",
        "video/webm",
        "video/quicktime",
    }
)


def _issue_route_secret_matches(headers: Any, configured_secret: str) -> bool:
    """Return True if the token-issue HTTP request carries credentials matching ``token_issue_secret``."""
    if not configured_secret:
        return True
    authorization = headers.get("Authorization") or headers.get("authorization")
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
        return hmac.compare_digest(supplied, configured_secret)
    header_token = headers.get("X-TerraAgent-Auth") or headers.get("x-terraagent-auth")
    if not header_token:
        return False
    return hmac.compare_digest(header_token.strip(), configured_secret)


class WebSocketChannel(BaseChannel):
    """Run a local WebSocket server; forward text/JSON messages to the message bus."""

    name = "websocket"
    display_name = "WebSocket"

    def __init__(
        self,
        config: Any,
        bus: MessageBus,
        *,
        session_manager: "TerraAgentSessionManager | None" = None,
        static_dist_path: Path | None = None,
        runtime_model_name: Callable[[], str | None] | None = None,
    ):
        if isinstance(config, dict):
            config = WebSocketConfig.model_validate(config)
        super().__init__(config, bus)
        self.config: WebSocketConfig = config
        # chat_id -> connections subscribed to it (fan-out target).
        self._subs: dict[str, set[Any]] = {}
        # connection -> chat_ids it is subscribed to (O(1) cleanup on disconnect).
        self._conn_chats: dict[Any, set[str]] = {}
        # connection -> default chat_id for legacy frames that omit routing.
        self._conn_default: dict[Any, str] = {}
        # Single-use tokens consumed at WebSocket handshake.
        self._issued_tokens: dict[str, float] = {}
        # Multi-use tokens for HTTP routes served beside WS; checked but not consumed.
        self._api_tokens: dict[str, float] = {}
        # API token -> stable WebUI identity used to bind TerraAgent REST session calls.
        self._api_token_identities: dict[str, dict[str, str]] = {}
        # stream_key -> buffered streaming text tail that may hold a half-formed
        # markdown image ref; flushed once the ref closes (TerraAgent only).
        self._stream_text_buffers: dict[str, str] = {}
        self._stop_event: asyncio.Event | None = None
        self._server_task: asyncio.Task[None] | None = None
        self._session_manager = session_manager
        self._static_dist_path: Path | None = (
            static_dist_path.resolve() if static_dist_path is not None else None
        )
        self._runtime_model_name = runtime_model_name
        # Process-local secret used to HMAC-sign media URLs. The signed URL is
        # the capability — anyone who holds a valid URL can fetch that one
        # file, nothing else. The secret regenerates on restart so links
        # become self-expiring (callers just refresh the session list).
        self._media_secret: bytes = secrets.token_bytes(32)
        from terraagent.session.transcript import TerraAgentTranscriptStore

        runner = (
            getattr(session_manager, "_runner", None) if session_manager is not None else None
        )
        self._transcript_store: Any | None = TerraAgentTranscriptStore(runner)

    def _get_transcript_store(self) -> Any:
        if self._transcript_store is None:
            from terraagent.session.transcript import TerraAgentTranscriptStore

            runner = (
                getattr(self._session_manager, "_runner", None)
                if self._session_manager is not None
                else None
            )
            self._transcript_store = TerraAgentTranscriptStore(runner)
        return self._transcript_store

    def _terraagent_config(self) -> Any:
        config = getattr(self._session_manager, "config", None)
        if config is None:
            raise RuntimeError("TerraAgent session manager config unavailable")
        return config

    @staticmethod
    def _chat_id_from_session_key(session_key: str) -> str:
        if session_key.startswith("websocket:"):
            parts = session_key.split(":")
            if len(parts) >= 3:
                return parts[2] or "api"
            return parts[1] if len(parts) > 1 else "api"
        return "api"

    # -- Subscription bookkeeping -------------------------------------------

    def _attach(self, connection: Any, chat_id: str) -> None:
        """Idempotently subscribe *connection* to *chat_id*."""
        self._subs.setdefault(chat_id, set()).add(connection)
        self._conn_chats.setdefault(connection, set()).add(chat_id)

    def _cleanup_connection(self, connection: Any) -> None:
        """Remove *connection* from every subscription set; safe to call multiple times."""
        chat_ids = self._conn_chats.pop(connection, set())
        for cid in chat_ids:
            subs = self._subs.get(cid)
            if subs is None:
                continue
            subs.discard(connection)
            if not subs:
                self._subs.pop(cid, None)
                # No subscribers left for this chat; drop any chat-keyed stream
                # buffer so an abrupt disconnect mid-stream cannot leak.
                self._stream_text_buffers.pop(cid, None)
        self._conn_default.pop(connection, None)

    def _webui_transcript_key(self, chat_id: str, *, sender_id: str | None = None) -> str:
        """Storage key for WebUI display transcripts.

        TerraAgent has per-user session stores; mirror that scope for the
        WebUI-only transcript file so two users can never replay each other's
        display history even if a chat id collides.
        """
        if sender_id:
            return f"websocket:{sender_id}:{chat_id}"
        return f"websocket:{chat_id}"

    @staticmethod
    def _sender_id_from_metadata(metadata: dict[str, Any] | None) -> str | None:
        if not isinstance(metadata, dict):
            return None
        return _clean_identity(metadata.get("origin_sender_id") or metadata.get("sender_id"))

    async def _maybe_push_active_goal_state(
        self, chat_id: str, sender_id: str | None = None
    ) -> None:
        """Replay an active sustained goal from session metadata after *chat_id* is subscribed.

        Goal metadata lives on the session JSONL and survives gateway restarts, but
        connected clients normally see it via ``goal_state`` / ``turn_end`` frames.
        Pushing here makes refresh + reconnect restore the strip without a new model turn.
        """
        if self._session_manager is None:
            return
        session_key = f"websocket:{chat_id}"
        if sender_id:
            from terraagent.runtime.context import (
                TerraAgentRunContext,
                bind_terraagent_context,
                reset_terraagent_context,
            )

            config = getattr(self._session_manager, "config", None)
            if config is None:
                return
            ctx = TerraAgentRunContext.from_config(
                config,
                sender_id=sender_id,
                chat_id=chat_id,
                session_key=session_key,
            )
            token = bind_terraagent_context(ctx)
            try:
                row = self._session_manager.read_session_file(session_key)
            finally:
                reset_terraagent_context(token)
        else:
            return
        meta = row.get("metadata", {}) if isinstance(row, dict) else {}
        if not isinstance(meta, dict):
            meta = {}
        blob = goal_state_ws_blob(meta)
        if not blob.get("active"):
            return
        await self.send_goal_state(chat_id, blob)

    async def _maybe_push_turn_run_wall_clock(self, chat_id: str) -> None:
        """Replay ``goal_status: running`` when a turn is still active (same-process refresh)."""
        t0 = websocket_turn_wall_started_at(chat_id)
        if t0 is None:
            return
        await self.send_goal_status(chat_id, "running", started_at=t0)

    async def _hydrate_after_subscribe(self, chat_id: str, sender_id: str | None = None) -> None:
        """Replay goal/run strip state after subscribe (same-process refresh)."""
        await self._maybe_push_active_goal_state(chat_id, sender_id=sender_id)
        await self._maybe_push_turn_run_wall_clock(chat_id)

    async def _send_event(self, connection: Any, event: str, **fields: Any) -> None:
        """Send a control event (attached, error, ...) to a single connection."""
        payload: dict[str, Any] = {"event": event}
        payload.update(fields)
        raw = json.dumps(payload, ensure_ascii=False)
        try:
            await connection.send(raw)
        except ConnectionClosed:
            self._cleanup_connection(connection)
        except Exception as e:
            self.logger.warning("failed to send {} event: {}", event, e)

    @classmethod
    def default_config(cls) -> dict[str, Any]:
        return WebSocketConfig().model_dump(by_alias=True)

    def _expected_path(self) -> str:
        return _normalize_config_path(self.config.path)

    def _build_ssl_context(self) -> ssl.SSLContext | None:
        cert = self.config.ssl_certfile.strip()
        key = self.config.ssl_keyfile.strip()
        if not cert and not key:
            return None
        if not cert or not key:
            raise ValueError(
                "ssl_certfile and ssl_keyfile must both be set for WSS, or both left empty"
            )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=cert, keyfile=key)
        return ctx

    _MAX_ISSUED_TOKENS = 10_000

    def _purge_expired_issued_tokens(self) -> None:
        now = time.monotonic()
        for token_key, expiry in list(self._issued_tokens.items()):
            if now > expiry:
                self._issued_tokens.pop(token_key, None)

    def _take_issued_token_if_valid(self, token_value: str | None) -> bool:
        """Validate and consume one issued token (single use per connection attempt).

        Uses single-step pop to minimize the window between lookup and removal;
        safe under asyncio's single-threaded cooperative model.
        """
        if not token_value:
            return False
        self._purge_expired_issued_tokens()
        expiry = self._issued_tokens.pop(token_value, None)
        if expiry is None:
            return False
        if time.monotonic() > expiry:
            return False
        return True

    def _handle_token_issue_http(self, connection: Any, request: Any) -> Any:
        secret = self.config.token_issue_secret.strip()
        if secret:
            if not _issue_route_secret_matches(request.headers, secret):
                return connection.respond(401, "Unauthorized")
        else:
            self.logger.warning(
                "token_issue_path is set but token_issue_secret is empty; "
                "any client can obtain connection tokens — set token_issue_secret for production."
            )
        self._purge_expired_issued_tokens()
        if len(self._issued_tokens) >= self._MAX_ISSUED_TOKENS:
            self.logger.error(
                "too many outstanding issued tokens ({}), rejecting issuance",
                len(self._issued_tokens),
            )
            return _http_json_response({"error": "too many outstanding tokens"}, status=429)
        token_value = f"tawt_{secrets.token_urlsafe(32)}"
        self._issued_tokens[token_value] = time.monotonic() + float(self.config.token_ttl_s)

        return _http_json_response({"token": token_value, "expires_in": self.config.token_ttl_s})

    async def _run_sync_http_handler(self, handler: Any, /, *args: Any, **kwargs: Any) -> Any:
        """Run a blocking HTTP handler off the asyncio event loop."""
        return await asyncio.to_thread(handler, *args, **kwargs)

    # -- HTTP dispatch ------------------------------------------------------

    async def _dispatch_http(self, connection: Any, request: WsRequest) -> Any:
        """Route an inbound HTTP request to a handler or to the WS upgrade path."""
        got, query = _parse_request_path(request.path)

        # 1. Token issue endpoint (legacy, optional, gated by configured secret).
        if self.config.token_issue_path:
            issue_expected = _normalize_config_path(self.config.token_issue_path)
            if got == issue_expected:
                return await self._run_sync_http_handler(
                    self._handle_token_issue_http,
                    connection,
                    request,
                )

        # 2. Bootstrap (`/webui/bootstrap`): mint WS/API tokens + shared session metadata.
        if got == "/webui/bootstrap":
            return await self._run_sync_http_handler(
                self._handle_bootstrap,
                connection,
                request,
            )

        # 3. REST handlers co-located with this channel (sessions, settings, …).
        if got == "/api/sessions":
            return await self._run_sync_http_handler(self._handle_sessions_list, request)

        if got == "/api/settings":
            return await self._run_sync_http_handler(self._handle_settings, request)

        if got == "/api/commands":
            return await self._run_sync_http_handler(self._handle_commands, request)

        if got == "/api/settings/update":
            return await self._run_sync_http_handler(self._handle_settings_update, request)

        if got == "/api/settings/provider/update":
            return await self._run_sync_http_handler(
                self._handle_settings_provider_update,
                request,
            )

        if got == "/api/settings/web-search/update":
            return await self._run_sync_http_handler(
                self._handle_settings_web_search_update,
                request,
            )

        m = re.match(r"^/api/sessions/([^/]+)/messages$", got)
        if m:
            return await self._run_sync_http_handler(
                self._handle_session_messages,
                request,
                m.group(1),
            )

        m = re.match(r"^/api/sessions/([^/]+)/webui-thread$", got)
        if m:
            return await self._run_sync_http_handler(
                self._handle_webui_thread_get,
                request,
                m.group(1),
            )

        # NOTE: websockets' HTTP parser only accepts GET, so we cannot expose a
        # true ``DELETE`` verb. The action is folded into the path instead.
        m = re.match(r"^/api/sessions/([^/]+)/delete$", got)
        if m:
            return await self._run_sync_http_handler(
                self._handle_session_delete,
                request,
                m.group(1),
            )

        # Signed media fetch: ``<sig>`` is an HMAC over ``<payload>``; the
        # payload identifies one sender/chat-scoped sandbox session file. See
        # :meth:`_sign_session_media_ref` for URL creation during replay.
        m = re.match(r"^/api/media/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)$", got)
        if m:
            return await self._run_sync_http_handler(
                self._handle_media_fetch,
                m.group(1),
                m.group(2),
            )

        # 4. WebSocket upgrade (the channel's primary purpose). Only run the
        # handshake gate on requests that actually ask to upgrade; otherwise
        # a bare ``GET /`` from the browser would be rejected as an
        # unauthorized WS handshake instead of serving the SPA's index.html.
        expected_ws = self._expected_path()
        if got == expected_ws and _is_websocket_upgrade(request):
            return self._authorize_websocket_handshake(connection, query)

        # 5. Static SPA serving (only if a build directory was wired in).
        if self._static_dist_path is not None:
            response = await self._run_sync_http_handler(self._serve_static, got)
            if response is not None:
                return response

        return connection.respond(404, "Not Found")

    # -- HTTP route handlers ------------------------------------------------

    def _check_api_token(self, request: WsRequest) -> bool:
        """Validate a request against the API token pool (multi-use, TTL-bound)."""
        return self._valid_api_token(request) is not None

    def _request_api_token(self, request: WsRequest) -> str | None:
        return _bearer_token(request.headers) or _query_first(_parse_query(request.path), "token")

    def _valid_api_token(self, request: WsRequest) -> str | None:
        self._purge_expired_api_tokens()
        token = self._request_api_token(request)
        if not token:
            return None
        expiry = self._api_tokens.get(token)
        if expiry is None or time.monotonic() > expiry:
            self._api_tokens.pop(token, None)
            self._api_token_identities.pop(token, None)
            return None
        return token

    def _purge_expired_api_tokens(self) -> None:
        now = time.monotonic()
        for token_key, expiry in list(self._api_tokens.items()):
            if now > expiry:
                self._api_tokens.pop(token_key, None)
                self._api_token_identities.pop(token_key, None)

    def _identity_from_request(self, request: Any) -> dict[str, str]:
        """Resolve a stable WebUI identity from headers/query parameters."""
        query = _parse_query(getattr(request, "path", "") or "")
        headers = getattr(request, "headers", {})
        sender_id = (
            _clean_identity(headers.get("X-TerraAgent-Sender-Id"))
            or _clean_identity(headers.get("x-terraagent-sender-id"))
            or _clean_identity(_query_first(query, "sender_id"))
        )
        out: dict[str, str] = {}
        if sender_id is not None:
            out["sender_id"] = sender_id
        return out

    def _remember_api_token_identity(
        self,
        token: str | None,
        *,
        sender_id: str | None = None,
        client_id: str | None = None,
    ) -> None:
        if not token or token not in self._api_tokens:
            return
        current = dict(self._api_token_identities.get(token, {}))
        sender = _clean_identity(sender_id) or current.get("sender_id")
        client = _clean_identity(client_id) or current.get("client_id")
        if sender is None:
            sender = client
        identity: dict[str, str] = {}
        if sender is not None:
            identity["sender_id"] = sender
        if client is not None:
            identity["client_id"] = client
        if identity:
            self._api_token_identities[token] = identity

    def _api_token_identity(self, request: WsRequest) -> tuple[str | None, dict[str, str] | None]:
        token = self._valid_api_token(request)
        if token is None:
            return None, None
        identity = self._api_token_identities.get(token)
        if not identity:
            request_identity = self._identity_from_request(request)
            if request_identity:
                self._api_token_identities[token] = request_identity
                identity = request_identity
        return token, identity

    @contextmanager
    def _terraagent_rest_context(
        self,
        request: WsRequest,
        *,
        session_key: str | None = None,
    ):
        """Bind trusted TerraAgent context for REST session operations."""
        token, identity = self._api_token_identity(request)
        _ = token
        sender_id = (identity or {}).get("sender_id")
        if not sender_id:
            raise RuntimeError("missing TerraAgent sender identity for API token")
        effective_session_key = session_key or "websocket:api"
        chat_id = self._chat_id_from_session_key(effective_session_key)
        from terraagent.runtime.context import (
            TerraAgentRunContext,
            bind_terraagent_context,
            reset_terraagent_context,
        )

        ctx = TerraAgentRunContext.from_config(
            self._terraagent_config(),
            sender_id=sender_id,
            chat_id=chat_id,
            session_key=effective_session_key,
        )
        ctx_token = bind_terraagent_context(ctx)
        try:
            yield ctx
        finally:
            reset_terraagent_context(ctx_token)

    def _handle_bootstrap(self, connection: Any, request: Any) -> Response:
        # TerraAgent delegates login authentication and sender binding to its
        # upstream ingress. Explicit channel credentials remain supported.
        secret = self.config.token_issue_secret.strip() or self.config.token.strip()
        if secret:
            if not _issue_route_secret_matches(request.headers, secret):
                return _http_error(401, "Unauthorized")
        # Cap outstanding tokens to avoid runaway growth from a misbehaving client.
        self._purge_expired_issued_tokens()
        self._purge_expired_api_tokens()
        if (
            len(self._issued_tokens) >= self._MAX_ISSUED_TOKENS
            or len(self._api_tokens) >= self._MAX_ISSUED_TOKENS
        ):
            return _http_response(
                json.dumps({"error": "too many outstanding tokens"}).encode("utf-8"),
                status=429,
                content_type="application/json; charset=utf-8",
            )
        token = f"tawt_{secrets.token_urlsafe(32)}"
        expiry = time.monotonic() + float(self.config.token_ttl_s)
        # Same string registered in both pools: the WS handshake consumes one copy
        # while the REST surface keeps validating the other until TTL expiry.
        self._issued_tokens[token] = expiry
        self._api_tokens[token] = expiry
        request_identity = self._identity_from_request(request)
        if request_identity:
            self._api_token_identities[token] = request_identity
        return _http_json_response(
            {
                "token": token,
                "ws_path": self._expected_path(),
                "expires_in": self.config.token_ttl_s,
                "model_name": _resolve_bootstrap_model_name(self._runtime_model_name),
            }
        )

    def _handle_sessions_list(self, request: WsRequest) -> Response:
        if not self._check_api_token(request):
            return _http_error(401, "Unauthorized")
        if self._session_manager is None:
            return _http_error(503, "session manager unavailable")
        try:
            with self._terraagent_rest_context(request):
                sessions = self._session_manager.list_sessions()
        except RuntimeError as e:
            return _http_error(400, str(e))
        # Sidebar/chat listing for WS-backed sessions only — CLI / Slack / etc.
        # keys are not intended for resume over this HTTP surface.
        cleaned = [
            {k: v for k, v in s.items() if k != "path"}
            for s in sessions
            if isinstance(s.get("key"), str) and s["key"].startswith("websocket:")
        ]
        return _http_json_response({"sessions": cleaned})

    def _settings_payload(self, *, requires_restart: bool = False) -> dict[str, Any]:
        from terraagent.config.loader import get_config_path, load_config
        from terraagent.providers.registry import PROVIDERS, find_by_name

        config = load_config()
        defaults = config.agents.defaults
        provider_name = config.get_provider_name(defaults.model) or defaults.provider
        provider = config.get_provider(defaults.model)
        selected_provider = provider_name
        if defaults.provider != "auto":
            spec = find_by_name(defaults.provider)
            selected_provider = spec.name if spec else provider_name
        providers = []
        for spec in PROVIDERS:
            provider_config = getattr(config.providers, spec.name, None)
            if provider_config is None or spec.is_oauth:
                continue
            providers.append(
                {
                    "name": spec.name,
                    "label": spec.label,
                    "configured": _provider_configured_for_settings(spec, provider_config),
                    "api_key_required": _provider_requires_api_key(spec),
                    "api_key_hint": _mask_secret_hint(provider_config.api_key),
                    "api_base": provider_config.api_base,
                    "default_api_base": spec.default_api_base or None,
                }
            )
        search_config = config.tools.web.search
        search_provider = (
            search_config.provider
            if search_config.provider in _WEB_SEARCH_PROVIDER_BY_NAME
            else "duckduckgo"
        )
        return {
            "agent": {
                "model": defaults.model,
                "provider": selected_provider,
                "resolved_provider": provider_name,
                "has_api_key": bool(provider and provider.api_key),
            },
            "providers": providers,
            "web_search": {
                "provider": search_provider,
                "api_key_hint": _mask_secret_hint(search_config.api_key),
                "base_url": search_config.base_url or None,
                "providers": list(_WEB_SEARCH_PROVIDER_OPTIONS),
            },
            "runtime": {
                "config_path": str(get_config_path().expanduser()),
            },
            "requires_restart": requires_restart,
        }

    def _handle_settings(self, request: WsRequest) -> Response:
        if not self._check_api_token(request):
            return _http_error(401, "Unauthorized")
        return _http_json_response(self._settings_payload())

    def _handle_commands(self, request: WsRequest) -> Response:
        if not self._check_api_token(request):
            return _http_error(401, "Unauthorized")
        return _http_json_response({"commands": builtin_command_palette()})

    def _handle_settings_update(self, request: WsRequest) -> Response:
        if not self._check_api_token(request):
            return _http_error(401, "Unauthorized")
        from terraagent.config.loader import load_config, save_config
        from terraagent.providers.registry import find_by_name

        query = _parse_query(request.path)
        config = load_config()
        defaults = config.agents.defaults
        changed = False

        model = _query_first(query, "model")
        if model is not None:
            model = model.strip()
            if not model:
                return _http_error(400, "model is required")
            if defaults.model != model:
                defaults.model = model
                changed = True

        provider = _query_first(query, "provider")
        if provider is not None:
            provider = provider.strip()
            if not provider:
                return _http_error(400, "provider is required")
            if find_by_name(provider) is None:
                return _http_error(400, "unknown provider")
            provider_config = getattr(config.providers, provider, None)
            spec = find_by_name(provider)
            if (
                provider_config is None
                or spec is None
                or not _provider_configured_for_settings(spec, provider_config)
            ):
                return _http_error(400, "provider is not configured")
            if defaults.provider != provider:
                defaults.provider = provider
                changed = True

        if changed:
            save_config(config)
        # LLM provider/model changes are hot-reloaded by TerraAgentLoop before each
        # new turn via the provider snapshot loader, so a restart is unnecessary.
        return _http_json_response(self._settings_payload(requires_restart=False))

    def _handle_settings_provider_update(self, request: WsRequest) -> Response:
        if not self._check_api_token(request):
            return _http_error(401, "Unauthorized")
        from terraagent.config.loader import load_config, save_config
        from terraagent.providers.registry import find_by_name

        query = _parse_query(request.path)
        provider_name = (_query_first(query, "provider") or "").strip()
        if not provider_name:
            return _http_error(400, "provider is required")
        spec = find_by_name(provider_name)
        if spec is None or spec.is_oauth:
            return _http_error(400, "unknown provider")

        config = load_config()
        provider_config = getattr(config.providers, spec.name, None)
        if provider_config is None:
            return _http_error(400, "unknown provider")

        changed = False
        if "api_key" in query or "apiKey" in query:
            api_key = _query_first(query, "api_key")
            if api_key is None:
                api_key = _query_first(query, "apiKey")
            api_key = (api_key or "").strip() or None
            if provider_config.api_key != api_key:
                provider_config.api_key = api_key
                changed = True

        if "api_base" in query or "apiBase" in query:
            api_base = _query_first(query, "api_base")
            if api_base is None:
                api_base = _query_first(query, "apiBase")
            api_base = (api_base or "").strip() or None
            if provider_config.api_base != api_base:
                provider_config.api_base = api_base
                changed = True

        if changed:
            save_config(config)
        # API key/base changes are picked up by the next provider snapshot refresh.
        return _http_json_response(self._settings_payload(requires_restart=False))

    def _handle_settings_web_search_update(self, request: WsRequest) -> Response:
        if not self._check_api_token(request):
            return _http_error(401, "Unauthorized")
        from terraagent.config.loader import load_config, save_config

        query = _parse_query(request.path)
        provider_name = (_query_first(query, "provider") or "").strip().lower()
        provider_option = _WEB_SEARCH_PROVIDER_BY_NAME.get(provider_name)
        if provider_option is None:
            return _http_error(400, "unknown web search provider")

        config = load_config()
        search_config = config.tools.web.search
        previous_provider = search_config.provider
        changed = False

        def set_value(attr: str, value: str | None) -> None:
            nonlocal changed
            if getattr(search_config, attr) != value:
                setattr(search_config, attr, value)
                changed = True

        if search_config.provider != provider_name:
            search_config.provider = provider_name
            changed = True

        credential = provider_option["credential"]
        if credential == "none":
            set_value("api_key", "")
            set_value("base_url", "")
        elif credential == "base_url":
            base_url = _query_first(query, "base_url")
            if base_url is None:
                base_url = _query_first(query, "baseUrl")
            base_url = base_url.strip() if base_url is not None else None
            if not base_url and previous_provider == provider_name and search_config.base_url:
                base_url = search_config.base_url
            if not base_url:
                return _http_error(400, "base_url is required")
            set_value("base_url", base_url)
            set_value("api_key", "")
        else:
            api_key = _query_first(query, "api_key")
            if api_key is None:
                api_key = _query_first(query, "apiKey")
            api_key = api_key.strip() if api_key is not None else None
            if not api_key and previous_provider == provider_name and search_config.api_key:
                api_key = search_config.api_key
            if not api_key:
                return _http_error(400, "api_key is required")
            set_value("api_key", api_key)
            set_value("base_url", "")

        if changed:
            save_config(config)
        return _http_json_response(self._settings_payload(requires_restart=False))

    @staticmethod
    def _is_websocket_channel_session_key(key: str) -> bool:
        """True when *key* is a ``websocket:…`` session exposed on this HTTP surface."""
        return key.startswith("websocket:")

    def _handle_session_messages(self, request: WsRequest, key: str) -> Response:
        if not self._check_api_token(request):
            return _http_error(401, "Unauthorized")
        if self._session_manager is None:
            return _http_error(503, "session manager unavailable")
        decoded_key = _decode_api_key(key)
        if decoded_key is None:
            return _http_error(400, "invalid session key")
        # Only ``websocket:…`` sessions are listed/served here — same boundary as
        # ``/api/sessions``. Block handcrafted URLs from probing CLI / Slack / etc.
        if not self._is_websocket_channel_session_key(decoded_key):
            return _http_error(404, "session not found")
        try:
            with self._terraagent_rest_context(request, session_key=decoded_key):
                data = self._session_manager.read_session_file(decoded_key)
                if data is not None:
                    messages = data.get("messages")
                    if isinstance(messages, list):
                        scrub_subagent_messages_for_channel(messages)
                    # Sign only current-user/current-session refs while the trusted
                    # REST context remains bound. Raw storage refs never reach the UI.
                    self._augment_media_urls(data)
        except RuntimeError as e:
            return _http_error(400, str(e))
        if data is None:
            return _http_error(404, "session not found")
        return _http_json_response(data)

    def _handle_webui_thread_get(self, request: WsRequest, key: str) -> Response:
        if not self._check_api_token(request):
            return _http_error(401, "Unauthorized")
        decoded_key = _decode_api_key(key)
        if decoded_key is None:
            return _http_error(400, "invalid session key")
        if not self._is_websocket_channel_session_key(decoded_key):
            return _http_error(404, "session not found")
        try:
            with self._terraagent_rest_context(request, session_key=decoded_key) as ctx:
                transcript_key = self._webui_transcript_key(
                    self._chat_id_from_session_key(decoded_key),
                    sender_id=ctx.sender_id,
                )
                store = self._get_transcript_store()
                data = store.build_response(
                    ctx,
                    transcript_key,
                    augment_user_media=self._augment_transcript_user_media,
                    rewrite_assistant_text=self._rewrite_replayed_assistant_text,
                    augment_assistant_media=self._augment_transcript_assistant_media,
                )
                if data is None and transcript_key != decoded_key:
                    data = store.build_response(
                        ctx,
                        decoded_key,
                        augment_user_media=self._augment_transcript_user_media,
                        rewrite_assistant_text=self._rewrite_replayed_assistant_text,
                        augment_assistant_media=self._augment_transcript_assistant_media,
                    )
                if data is not None:
                    # The sender-scoped transcript key is an internal buffer/storage
                    # detail. Keep the public WebUI session key identical to the
                    # session requested by the client.
                    data["sessionKey"] = decoded_key
        except RuntimeError as e:
            return _http_error(400, str(e))
        if data is None:
            return _http_error(404, "webui thread not found")
        return _http_json_response(data)

    def _try_append_webui_transcript(
        self,
        chat_id: str,
        wire: dict[str, Any],
        *,
        sender_id: str | None = None,
    ) -> None:
        sk = self._webui_transcript_key(chat_id, sender_id=sender_id)
        try:
            dup = json.loads(json.dumps(wire, ensure_ascii=False))
            if not sender_id:
                return
            from terraagent.runtime.context import TerraAgentRunContext

            ctx = TerraAgentRunContext.from_config(
                self._terraagent_config(),
                sender_id=sender_id,
                chat_id=chat_id,
                session_key=f"websocket:{chat_id}",
            )
            self._get_transcript_store().append_object(ctx, sk, dup)
        except (ValueError, TypeError) as e:
            self.logger.warning("webui transcript append failed: {}", e)

    def _augment_transcript_user_media(self, paths: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for pstr in paths:
            path = Path(pstr)
            att = self._sign_or_stage_media_path(path, media_ref=pstr)
            if att is None:
                continue
            mime, _ = mimetypes.guess_type(path.name)
            kind = "video" if mime and mime.startswith("video/") else "image"
            out.append(
                {"kind": kind, "url": att["url"], "name": att.get("name", path.name)},
            )
        return out

    @staticmethod
    def _transcript_media_kind(name: str) -> str:
        mime, _ = mimetypes.guess_type(name)
        return "video" if mime and mime.startswith("video/") else "image"

    def _augment_transcript_assistant_media(
        self,
        record: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Hydrate stable assistant session references."""
        raw_refs = record.get("media_refs")
        if isinstance(raw_refs, list):
            hydrated: list[dict[str, Any]] = []
            for raw in raw_refs:
                if not isinstance(raw, dict):
                    continue
                scope = raw.get("scope")
                path_value = raw.get("path")
                if not isinstance(path_value, str) or not path_value:
                    continue
                name_value = raw.get("name")
                name = str(name_value) if name_value else Path(path_value).name
                att: dict[str, str] | None = None
                if scope == "session":
                    att = self._sign_or_stage_media_path(
                        Path(path_value),
                        media_ref=path_value,
                    )
                if att is None:
                    continue
                hydrated.append(
                    {
                        "kind": self._transcript_media_kind(name),
                        "url": att["url"],
                        "name": name,
                    }
                )
            return hydrated

        legacy = record.get("media_urls")
        if not isinstance(legacy, list):
            return []
        hydrated = []
        for raw in legacy:
            if not isinstance(raw, dict) or not isinstance(raw.get("url"), str):
                continue
            old_url = str(raw["url"])
            if old_url.startswith("/api/media/"):
                url = self._refresh_persisted_media_url(old_url)
                if url is None:
                    continue
            elif old_url.startswith(("http://", "https://", "data:")):
                url = old_url
            else:
                continue
            name = str(raw.get("name") or "")
            hydrated.append(
                {
                    "kind": self._transcript_media_kind(name),
                    "url": url,
                    "name": name,
                }
            )
        return hydrated

    async def _handle_message(
        self,
        sender_id: str,
        chat_id: str,
        content: str,
        media: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        session_key: str | None = None,
        is_dm: bool = False,
    ) -> None:
        meta = metadata or {}
        if meta.get("webui"):
            user_obj: dict[str, Any] = {
                "event": "user",
                "chat_id": chat_id,
                "text": content,
            }
            if media:
                user_obj["media_paths"] = list(media)
            self._try_append_webui_transcript(chat_id, user_obj, sender_id=sender_id)
        meta = {**meta, "origin_sender_id": sender_id}
        await super()._handle_message(
            sender_id,
            chat_id,
            content,
            media,
            meta,
            session_key,
            is_dm,
        )

    def _augment_media_urls(self, payload: dict[str, Any]) -> None:
        """Mutate *payload* in place: each message's ``media`` path list is
        replaced by a parallel ``media_urls`` list of signed fetch URLs.

        Messages without media or with non-string path entries are left
        untouched. Only ``data/`` and ``assets/`` references in the currently
        bound user/session can be signed. Raw storage paths never reach the
        client.
        """
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            media = msg.get("media")
            if not isinstance(media, list) or not media:
                continue
            urls: list[dict[str, str]] = []
            for entry in media:
                if not isinstance(entry, str) or not entry:
                    continue
                signed = self._sign_session_media_ref(entry)
                if signed is None:
                    continue
                urls.append({"url": signed, "name": Path(entry).name})
            if urls:
                msg["media_urls"] = urls
            # Always drop the raw paths from the wire payload.
            msg.pop("media", None)

    def _bind_outbound_terraagent_context(self, sender_id: str | None, chat_id: str) -> Any | None:
        """Bind a TerraAgent context for outbound media signing; return token or None.

        Outbound delivery happens in a dispatcher task where the agent-turn
        context has already been reset, so signing inline/attached session
        media needs a freshly bound context for this sender/chat.
        """
        if not sender_id:
            return None
        try:
            from terraagent.runtime.context import (
                TerraAgentRunContext,
                bind_terraagent_context,
            )

            ctx = TerraAgentRunContext.from_config(
                self._terraagent_config(),
                sender_id=sender_id,
                chat_id=chat_id,
                session_key=f"websocket:{chat_id}",
            )
            return bind_terraagent_context(ctx)
        except Exception as exc:
            self.logger.warning("failed to bind outbound TerraAgent context: {}", exc)
            return None

    def _rewrite_inline_session_media(self, text: str) -> str:
        """Rewrite markdown inline image refs to signed media URLs.

        Only session-relative ``assets/``/``data/`` (or sandbox-absolute
        session) targets are rewritten; http(s) and already-signed URLs are
        left untouched because :meth:`_session_media_rel` returns None for them.
        Requires a TerraAgent context to be bound by the caller.
        """
        from terraagent.runtime.context import current_terraagent_context

        ctx = current_terraagent_context()
        if ctx is None:
            return text

        def _replace(match: re.Match[str]) -> str:
            target = match.group("target").strip()
            rel = self._session_media_rel(ctx, target)
            if rel is None:
                return match.group(0)
            signed = self._sign_session_media_rel(ctx, rel)
            return f"{match.group('prefix')}({signed})"

        return _INLINE_MD_IMAGE_RE.sub(_replace, text)

    def _session_media_rel(self, ctx: Any, ref: str) -> str | None:
        """Normalize a media reference to a session-relative data/ or assets/ path."""
        normalized = str(ref or "").replace("\\", "/").strip()
        if not normalized:
            return None
        session_prefix = f"{ctx.layout.sandbox_session_root}/"
        if normalized.startswith(session_prefix):
            normalized = normalized[len(session_prefix) :]
        rel = posixpath.normpath(normalized)
        if rel in {"", "."} or rel.startswith("../") or rel.startswith("/"):
            return None
        if rel.startswith("data/") or rel.startswith("assets/"):
            return rel
        return None

    def _session_upload_ref(self, ctx: Any, ref: str) -> str | None:
        """Normalize a previously-uploaded file reference under session data/."""
        rel = self._session_media_rel(ctx, ref)
        if rel is None:
            return None
        return rel if rel.startswith("data/") else None

    def _sign_session_media_rel(self, ctx: Any, rel: str) -> str:
        payload_str = f"{ctx.sender_id}|{ctx.chat_id}|{rel}"
        payload = _b64url_encode(payload_str.encode("utf-8"))
        mac = hmac.new(self._media_secret, payload.encode("ascii"), hashlib.sha256).digest()[:16]
        return f"/api/media/{_b64url_encode(mac)}/{payload}"

    def _refresh_persisted_media_url(self, url: str) -> str | None:
        """Issue a current signature for a validated URL read from transcript storage.

        The old HMAC cannot be verified after a restart. Trust is rebuilt from
        the authenticated replay context and a strictly scoped payload instead.
        """
        match = _SIGNED_MEDIA_URL_RE.fullmatch(str(url or "").strip())
        if match is None:
            return None
        try:
            old_mac = _b64url_decode(match.group("sig"))
            decoded = _b64url_decode(match.group("payload")).decode("utf-8")
        except (ValueError, binascii.Error, UnicodeDecodeError):
            return None
        if len(old_mac) != 16:
            return None

        from terraagent.runtime.context import current_terraagent_context

        ctx = current_terraagent_context()
        if ctx is None:
            return None
        parts = decoded.split("|", 2)
        if len(parts) != 3:
            return None
        sender_id, chat_id, raw_rel = parts
        if sender_id != ctx.sender_id or chat_id != ctx.chat_id:
            return None
        normalized = raw_rel.replace("\\", "/").strip()
        rel = posixpath.normpath(normalized)
        if rel != normalized or self._session_media_rel(ctx, rel) != rel:
            return None
        return self._sign_session_media_rel(ctx, rel)

    def _rewrite_replayed_assistant_text(self, text: str) -> str:
        """Refresh legacy media URLs, then sign stable inline session refs."""

        def _refresh(match: re.Match[str]) -> str:
            target = match.group("target").strip()
            refreshed = self._refresh_persisted_media_url(target)
            if refreshed is None:
                return match.group(0)
            return f"{match.group('prefix')}({refreshed})"

        refreshed = _INLINE_MD_IMAGE_RE.sub(_refresh, text)
        return self._rewrite_inline_session_media(refreshed)

    def _sign_session_media_ref(self, ref: str | Path) -> str | None:
        """Sign a media reference scoped to the currently bound session.

        Only ``data/`` and ``assets/`` references are accepted. The URL is
        self-authenticating and carries the trusted sender/chat identity, so
        the fetch path can read the exact file through sandbox-runner without
        exposing an arbitrary host-path primitive.
        """
        from terraagent.runtime.context import current_terraagent_context

        ctx = current_terraagent_context()
        if ctx is None:
            return None
        rel = self._session_media_rel(ctx, str(ref))
        if rel is None:
            return None
        return self._sign_session_media_rel(ctx, rel)

    def _sign_or_stage_media_path(
        self,
        path: Path,
        *,
        media_ref: str | None = None,
    ) -> dict[str, str] | None:
        """Return a signed media URL payload for *path*.

        Session media is signed in place. Generated local files are copied to
        the current user's sandbox session through sandbox-runner first.
        """
        ref = media_ref if media_ref is not None else path.as_posix()
        from terraagent.runtime.context import current_terraagent_context

        ctx = current_terraagent_context()
        if ctx is None:
            return None
        rel = self._session_media_rel(ctx, ref)
        if rel is not None:
            return {
                "url": self._sign_session_media_rel(ctx, rel),
                "name": Path(rel).name,
                "scope": "session",
                "path": rel,
            }
        if path.is_file():
            from terraagent.sandbox.client import TerraAgentSandboxClient

            runner = (
                getattr(self._session_manager, "_runner", None)
                if self._session_manager is not None
                else None
            ) or TerraAgentSandboxClient(ctx.config)
            safe_name = safe_filename(path.name) or "attachment"
            dest_rel = f"assets/{uuid.uuid4().hex[:12]}-{safe_name}"
            sandbox_dest = f"{ctx.layout.sandbox_session_root}/{dest_rel}"
            try:
                runner.internal_write_bytes_atomic(sandbox_dest, path.read_bytes(), ctx)
            except Exception as exc:
                self.logger.warning("failed to stage outbound session media {}: {}", path, exc)
                return None
            return {
                "url": self._sign_session_media_rel(ctx, dest_rel),
                "name": path.name,
                "scope": "session",
                "path": dest_rel,
            }
        return None

    def _handle_terraagent_media_fetch(
        self,
        sender_id: str,
        chat_id: str,
        rel: str,
    ) -> Response:
        rel = rel.replace("\\", "/").lstrip("/")
        if ".." in rel.split("/"):
            return _http_error(404, "not found")
        if not (rel.startswith("data/") or rel.startswith("assets/")):
            return _http_error(404, "not found")
        from terraagent.runtime.context import TerraAgentRunContext
        from terraagent.sandbox.client import TerraAgentSandboxClient

        ctx = TerraAgentRunContext.from_config(
            self._terraagent_config(),
            sender_id=sender_id,
            chat_id=chat_id,
            session_key=f"websocket:{chat_id}",
        )
        sandbox_path = f"{ctx.layout.sandbox_session_root}/{rel}"
        runner = (
            getattr(self._session_manager, "_runner", None)
            if self._session_manager is not None
            else None
        ) or TerraAgentSandboxClient(ctx.config)
        try:
            body = runner.internal_read_bytes(sandbox_path, ctx)
        except Exception:
            return _http_error(500, "read error")
        if not body:
            return _http_error(404, "not found")
        mime, _ = mimetypes.guess_type(Path(rel).name)
        if mime not in _MEDIA_ALLOWED_MIMES:
            mime = "application/octet-stream"
        return _http_response(
            body,
            content_type=mime,
            extra_headers=[
                ("Cache-Control", "private, max-age=31536000, immutable"),
                ("X-Content-Type-Options", "nosniff"),
            ],
        )

    def _handle_media_fetch(self, sig: str, payload: str) -> Response:
        """Serve a single media file previously signed via
        :meth:`_sign_session_media_ref`. Validates the signature, decodes the
        payload to a sender/chat-scoped relative path, and streams bytes with a
        long-lived immutable cache header (the URL already encodes the
        file identity, so caches can be aggressive)."""
        try:
            provided_mac = _b64url_decode(sig)
        except (ValueError, binascii.Error):
            return _http_error(401, "invalid signature")
        expected_mac = hmac.new(
            self._media_secret, payload.encode("ascii"), hashlib.sha256
        ).digest()[:16]
        if not hmac.compare_digest(expected_mac, provided_mac):
            return _http_error(401, "invalid signature")
        try:
            rel_bytes = _b64url_decode(payload)
            rel_str = rel_bytes.decode("utf-8")
        except (ValueError, binascii.Error, UnicodeDecodeError):
            return _http_error(400, "invalid payload")
        parts = rel_str.split("|", 2)
        if len(parts) != 3:
            return _http_error(400, "invalid payload")
        return self._handle_terraagent_media_fetch(parts[0], parts[1], parts[2])

    def _handle_session_delete(self, request: WsRequest, key: str) -> Response:
        if not self._check_api_token(request):
            return _http_error(401, "Unauthorized")
        if self._session_manager is None:
            return _http_error(503, "session manager unavailable")
        decoded_key = _decode_api_key(key)
        if decoded_key is None:
            return _http_error(400, "invalid session key")
        # Same boundary as ``_handle_session_messages``: mutations apply only to
        # websocket-channel sessions; deletion unlinks local JSONL — keep scope narrow.
        if not self._is_websocket_channel_session_key(decoded_key):
            return _http_error(404, "session not found")
        try:
            with self._terraagent_rest_context(request, session_key=decoded_key) as ctx:
                deleted = self._session_manager.delete_session(decoded_key)
                transcript_key = self._webui_transcript_key(
                    self._chat_id_from_session_key(decoded_key),
                    sender_id=ctx.sender_id,
                )
                store = self._get_transcript_store()
                store.delete(ctx, transcript_key)
                if transcript_key != decoded_key:
                    store.delete(ctx, decoded_key)
        except RuntimeError as e:
            return _http_error(400, str(e))
        return _http_json_response({"deleted": bool(deleted)})

    def _serve_static(self, request_path: str) -> Response | None:
        """Resolve *request_path* against the built SPA directory; SPA fallback to index.html."""
        assert self._static_dist_path is not None
        rel = request_path.lstrip("/")
        if not rel:
            rel = "index.html"
        # Reject path-traversal attempts and absolute targets.
        if ".." in rel.split("/") or rel.startswith("/"):
            return _http_error(403, "Forbidden")
        candidate = (self._static_dist_path / rel).resolve()
        try:
            candidate.relative_to(self._static_dist_path)
        except ValueError:
            return _http_error(403, "Forbidden")
        if not candidate.is_file():
            # Do not SPA-fallback asset URLs (e.g. /favicon.ico); returning HTML
            # breaks tab icons and /brand/* images in browsers.
            if Path(rel).suffix.lower() in _STATIC_ASSET_SUFFIXES:
                return None
            # SPA history-mode fallback: unknown routes serve index.html so the
            # client-side router can render them.
            index = self._static_dist_path / "index.html"
            if index.is_file():
                candidate = index
            else:
                return None
        try:
            body = candidate.read_bytes()
        except OSError as e:
            self.logger.warning("static: failed to read {}: {}", candidate, e)
            return _http_error(500, "Internal Server Error")
        ctype, _ = mimetypes.guess_type(candidate.name)
        if ctype is None:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in {"application/javascript", "application/json"}:
            ctype = f"{ctype}; charset=utf-8"
        # Hash-named build assets are cache-friendly; index.html must stay fresh.
        if candidate.name == "index.html":
            cache = "no-cache"
        else:
            cache = "public, max-age=31536000, immutable"
        return _http_response(
            body,
            status=200,
            content_type=ctype,
            extra_headers=[("Cache-Control", cache)],
        )

    def _authorize_websocket_handshake(self, connection: Any, query: dict[str, list[str]]) -> Any:
        sender_id = _handshake_sender_id(query)
        if sender_id is None:
            return connection.respond(400, "missing or invalid sender_id")
        if not self.is_allowed(sender_id):
            return connection.respond(403, "Forbidden")

        supplied = _query_first(query, "token")
        static_token = self.config.token.strip()
        if static_token:
            if supplied and hmac.compare_digest(supplied, static_token):
                return None
            if supplied and self._take_issued_token_if_valid(supplied):
                return None
            return connection.respond(401, "Unauthorized")

        if self.config.websocket_requires_token:
            if supplied and self._take_issued_token_if_valid(supplied):
                return None
            return connection.respond(401, "Unauthorized")

        # Optional-token deployments may still receive an issued token. Consume
        # it once so the single-use credential cannot be replayed later.
        if supplied:
            self._take_issued_token_if_valid(supplied)
        return None

    async def start(self) -> None:
        from terraagent.utils.logging_bridge import redirect_lib_logging

        redirect_lib_logging("websockets", level="WARNING")

        self._running = True
        self._stop_event = asyncio.Event()

        ssl_context = self._build_ssl_context()
        scheme = "wss" if ssl_context else "ws"

        async def process_request(
            connection: ServerConnection,
            request: WsRequest,
        ) -> Any:
            return await self._dispatch_http(connection, request)

        async def handler(connection: ServerConnection) -> None:
            await self._connection_loop(connection)

        self.logger.info(
            "WebSocket server listening on {}://{}:{}{}",
            scheme,
            self.config.host,
            self.config.port,
            self.config.path,
        )
        if self.config.token_issue_path:
            self.logger.info(
                "WebSocket token issue route: {}://{}:{}{}",
                scheme,
                self.config.host,
                self.config.port,
                _normalize_config_path(self.config.token_issue_path),
            )

        async def runner() -> None:
            async with serve(
                handler,
                self.config.host,
                self.config.port,
                process_request=process_request,
                max_size=self.config.max_message_bytes,
                ping_interval=self.config.ping_interval_s,
                ping_timeout=self.config.ping_timeout_s,
                ssl=ssl_context,
            ):
                assert self._stop_event is not None
                await self._stop_event.wait()

        self._server_task = asyncio.create_task(runner())
        await self._server_task

    async def _connection_loop(self, connection: Any) -> None:
        request = connection.request
        path_part = request.path if request else "/"
        _, query = _parse_request_path(path_part)
        sender_id = _handshake_sender_id(query)
        if sender_id is None:
            self.logger.warning("WS connection missing sender_id after handshake gate")
            return
        supplied_token = _query_first(query, "token")
        self._remember_api_token_identity(supplied_token, sender_id=sender_id)

        default_chat_id = str(uuid.uuid4())

        ready_payload: dict[str, Any] = {
            "event": "ready",
            "chat_id": default_chat_id,
        }
        ready_payload["sender_id"] = sender_id

        try:
            await connection.send(json.dumps(ready_payload, ensure_ascii=False))
            # Register only after ready is successfully sent to avoid out-of-order sends
            self._conn_default[connection] = default_chat_id
            self._attach(connection, default_chat_id)
            await self._hydrate_after_subscribe(default_chat_id, sender_id=sender_id)

            async for raw in connection:
                if isinstance(raw, bytes):
                    try:
                        raw = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        self.logger.warning("ignoring non-utf8 binary frame")
                        continue

                envelope = _parse_envelope(raw)
                if envelope is not None:
                    await self._dispatch_envelope(connection, sender_id, envelope)
                    continue

                content = _parse_inbound_payload(raw)
                if content is None:
                    continue
                # WebSocket already authenticates at handshake time (token),
                # so pairing is not applicable. Treat as non-DM to avoid
                # sending pairing codes to an already-authenticated client.
                await self._handle_message(
                    sender_id=sender_id,
                    chat_id=default_chat_id,
                    content=content,
                    metadata={"remote": getattr(connection, "remote_address", None)},
                    is_dm=False,
                )
        except Exception as e:
            self.logger.debug("connection ended: {}", e)
        finally:
            self._cleanup_connection(connection)

    def _save_envelope_media(
        self,
        media: list[Any],
        *,
        sender_id: str | None = None,
        chat_id: str | None = None,
    ) -> tuple[list[str], str | None]:
        """Decode and persist ``media`` items from a ``message`` envelope.

        Returns ``(paths, None)`` on success or ``([], reason)`` on the first
        failure — the caller is expected to surface ``reason`` to the client
        and skip publishing so no half-formed message ever reaches the agent.
        On failure, any files already written to disk earlier in the same
        call are unlinked so partial ingress doesn't leak orphan files.
        ``reason`` is a short, stable token suitable for UI localization.

        Shape: ``list[{"data_url": str, "name"?: str | None}]``.
        """
        image_count = 0
        video_count = 0
        for item in media:
            mime = (
                _extract_data_url_mime(item.get("data_url", "")) if isinstance(item, dict) else None
            )
            if mime in _VIDEO_MIME_ALLOWED:
                video_count += 1
            elif mime in _IMAGE_MIME_ALLOWED:
                image_count += 1
        if image_count > _MAX_IMAGES_PER_MESSAGE:
            return [], "too_many_images"
        if video_count > _MAX_VIDEOS_PER_MESSAGE:
            return [], "too_many_videos"

        if sender_id is None or chat_id is None:
            return [], "malformed"
        from terraagent.runtime.context import TerraAgentRunContext
        from terraagent.sandbox.client import TerraAgentSandboxClient

        ctx = TerraAgentRunContext.from_config(
            self._terraagent_config(),
            sender_id=sender_id,
            chat_id=chat_id,
            session_key=f"websocket:{chat_id}",
        )
        runner = (
            getattr(self._session_manager, "_runner", None)
            if self._session_manager is not None
            else None
        ) or TerraAgentSandboxClient(ctx.config)
        paths: list[str] = []
        owned_paths: list[str] = []

        def _abort(reason: str) -> tuple[list[str], str]:
            for p in owned_paths:
                try:
                    runner.internal_delete_file(f"{ctx.layout.sandbox_session_root}/{p}", ctx)
                except Exception as exc:
                    self.logger.warning("failed to delete partial session media {}: {}", p, exc)
            return [], reason

        for item in media:
            if not isinstance(item, dict):
                return _abort("malformed")
            ref = item.get("ref")
            if ref is not None:
                if not isinstance(ref, str):
                    return _abort("malformed")
                rel = self._session_upload_ref(ctx, ref)
                if rel is None:
                    return _abort("ref")
                paths.append(rel)
                continue
            data_url = item.get("data_url")
            if not isinstance(data_url, str) or not data_url:
                return _abort("malformed")
            mime = _extract_data_url_mime(data_url)
            if mime is None:
                return _abort("decode")
            if mime not in _UPLOAD_MIME_ALLOWED:
                return _abort("mime")
            is_video = mime in _VIDEO_MIME_ALLOWED
            max_bytes = _MAX_VIDEO_BYTES if is_video else _MAX_IMAGE_BYTES
            m = re.match(r"^data:([^;]+);base64,(.+)$", data_url, re.DOTALL)
            if not m:
                return _abort("decode")
            mime_type, b64_payload = m.group(1), m.group(2)
            try:
                raw = base64.b64decode(b64_payload)
            except Exception:
                return _abort("decode")
            if len(raw) > max_bytes:
                return _abort("size")
            ext = mimetypes.guess_extension(mime_type) or ".bin"
            filename = f"{uuid.uuid4().hex[:12]}{ext}"
            rel = f"data/{safe_filename(filename)}"
            sandbox_path = f"{ctx.layout.sandbox_session_root}/{rel}"
            try:
                runner.internal_write_bytes_atomic(sandbox_path, raw, ctx)
            except Exception as exc:
                self.logger.warning("TerraAgent media write failed: {}", exc)
                return _abort("decode")
            paths.append(rel)
            owned_paths.append(rel)
        return paths, None

    async def _dispatch_envelope(
        self,
        connection: Any,
        sender_id: str,
        envelope: dict[str, Any],
    ) -> None:
        """Route one typed inbound envelope (``new_chat`` / ``attach`` / ``message``)."""
        t = envelope.get("type")
        if t == "new_chat":
            new_id = str(uuid.uuid4())
            self._attach(connection, new_id)
            await self._send_event(connection, "attached", chat_id=new_id)
            await self._hydrate_after_subscribe(new_id, sender_id=sender_id)
            return
        if t == "attach":
            cid = envelope.get("chat_id")
            if not _is_valid_chat_id(cid):
                await self._send_event(connection, "error", detail="invalid chat_id")
                return
            self._attach(connection, cid)
            await self._send_event(connection, "attached", chat_id=cid)
            await self._hydrate_after_subscribe(cid, sender_id=sender_id)
            return
        if t == "message":
            cid = envelope.get("chat_id")
            content = envelope.get("content")
            if not _is_valid_chat_id(cid):
                await self._send_event(connection, "error", detail="invalid chat_id")
                return
            if not isinstance(content, str):
                await self._send_event(connection, "error", detail="missing content")
                return

            raw_media = envelope.get("media")
            media_paths: list[str] = []
            if raw_media is not None:
                if not isinstance(raw_media, list):
                    await self._send_event(
                        connection,
                        "error",
                        detail="image_rejected",
                        reason="malformed",
                    )
                    return
                media_paths, reason = await asyncio.to_thread(
                    self._save_envelope_media,
                    raw_media,
                    sender_id=sender_id,
                    chat_id=cid,
                )
                if reason is not None:
                    await self._send_event(
                        connection,
                        "error",
                        detail="image_rejected",
                        reason=reason,
                    )
                    return

            # Allow image-only turns (content may be empty when media is attached).
            if not content.strip() and not media_paths:
                await self._send_event(connection, "error", detail="missing content")
                return

            # Auto-attach on first use so clients can one-shot without a separate attach.
            self._attach(connection, cid)
            await self._hydrate_after_subscribe(cid, sender_id=sender_id)
            metadata: dict[str, Any] = {"remote": getattr(connection, "remote_address", None)}
            if envelope.get("webui") is True:
                metadata["webui"] = True
            await self._handle_message(
                sender_id=sender_id,
                chat_id=cid,
                content=content,
                media=media_paths or None,
                metadata=metadata,
                is_dm=False,
            )
            return
        await self._send_event(connection, "error", detail=f"unknown type: {t!r}")

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._stop_event:
            self._stop_event.set()
        if self._server_task:
            try:
                await self._server_task
            except Exception as e:
                self.logger.warning("server task error during shutdown: {}", e)
            self._server_task = None
        self._subs.clear()
        self._conn_chats.clear()
        self._conn_default.clear()
        self._issued_tokens.clear()
        self._api_tokens.clear()
        self._api_token_identities.clear()
        self._stream_text_buffers.clear()

    async def _safe_send_to(self, connection: Any, raw: str, *, label: str = "") -> None:
        """Send a raw frame to one connection, cleaning up on ConnectionClosed."""
        try:
            await connection.send(raw)
        except ConnectionClosed:
            self._cleanup_connection(connection)
            self.logger.warning("connection gone{}", label)
        except Exception:
            self.logger.exception("send failed{}", label)
            raise

    async def send(self, msg: OutboundMessage) -> None:
        if msg.metadata.get("_runtime_model_updated"):
            await self.send_runtime_model_updated(
                model_name=msg.metadata.get("model"),
                model_preset=msg.metadata.get("model_preset"),
            )
            return

        sender_id = self._sender_id_from_metadata(msg.metadata)
        # Snapshot the subscriber set so ConnectionClosed cleanups mid-iteration are safe.
        conns = list(self._subs.get(msg.chat_id, ()))
        if not conns:
            if (
                msg.metadata.get("_progress")
                or msg.metadata.get("_file_edit_events")
                or msg.metadata.get("_turn_end")
                or msg.metadata.get("_session_updated")
                or msg.metadata.get("_goal_status")
                or msg.metadata.get("_goal_state_sync")
            ):
                self.logger.debug("no active subscribers for chat_id={}", msg.chat_id)
            else:
                self.logger.warning("no active subscribers for chat_id={}", msg.chat_id)
            return
        if msg.metadata.get("_goal_state_sync"):
            blob = msg.metadata.get("goal_state")
            await self.send_goal_state(
                msg.chat_id, blob if isinstance(blob, dict) else {"active": False}
            )
            return
        if msg.metadata.get("_goal_status"):
            status = msg.metadata.get("goal_status")
            if status in ("running", "idle"):
                started_raw = msg.metadata.get("started_at", msg.metadata.get("goal_started_at"))
                await self.send_goal_status(
                    msg.chat_id,
                    status,
                    started_at=float(started_raw) if isinstance(started_raw, int | float) else None,
                )
            return
        # Signal that the agent has fully finished processing the current turn.
        if msg.metadata.get("_turn_end"):
            lat = msg.metadata.get("latency_ms")
            lat_i = int(lat) if isinstance(lat, (int, float)) else None
            gs = msg.metadata.get("goal_state")
            gs_blob = gs if isinstance(gs, dict) else None
            stop_reason = msg.metadata.get("stop_reason")
            await self.send_turn_end(
                msg.chat_id,
                latency_ms=lat_i,
                goal_state=gs_blob,
                stop_reason=stop_reason if isinstance(stop_reason, str) else None,
                metadata=msg.metadata,
            )
            return
        if msg.metadata.get("_session_updated"):
            scope = msg.metadata.get("_session_update_scope")
            await self.send_session_updated(
                msg.chat_id,
                scope=scope if isinstance(scope, str) else None,
            )
            return
        if msg.metadata.get("_file_edit_events"):
            payload: dict[str, Any] = {
                "event": "file_edit",
                "chat_id": msg.chat_id,
                "edits": msg.metadata["_file_edit_events"],
            }
            self._try_append_webui_transcript(msg.chat_id, payload, sender_id=sender_id)
            raw = json.dumps(payload, ensure_ascii=False)
            for connection in conns:
                await self._safe_send_to(connection, raw, label=" ")
            return
        text = msg.content
        persisted_payload: dict[str, Any] = {
            "event": "message",
            "chat_id": msg.chat_id,
            "text": text,
        }
        if msg.reply_to:
            persisted_payload["reply_to"] = msg.reply_to
        lat = msg.metadata.get("latency_ms")
        if isinstance(lat, (int, float)):
            persisted_payload["latency_ms"] = int(lat)
        stop_reason = msg.metadata.get("stop_reason")
        if isinstance(stop_reason, str):
            persisted_payload["stop_reason"] = stop_reason
        if msg.metadata.get("_tool_events"):
            persisted_payload["tool_events"] = msg.metadata["_tool_events"]
        agent_ui = msg.metadata.get(OUTBOUND_META_AGENT_UI)
        if agent_ui is not None:
            persisted_payload["agent_ui"] = agent_ui
        if msg.metadata.get("_tool_hint"):
            persisted_payload["kind"] = "tool_hint"
        elif msg.metadata.get("_progress"):
            persisted_payload["kind"] = "progress"

        payload = json.loads(json.dumps(persisted_payload, ensure_ascii=False))
        # Outbound dispatch runs in a task without the agent-turn TerraAgent
        # context bound, so inline ``assets/`` image refs and ``media`` paths
        # cannot be signed. Keep stable refs in the transcript and sign only
        # the browser-facing copy while a context for this chat is bound.
        outbound_token = self._bind_outbound_terraagent_context(sender_id, msg.chat_id)
        try:
            if isinstance(text, str) and text:
                payload["text"] = self._rewrite_inline_session_media(text)
            if msg.media:
                payload["media"] = msg.media
                urls: list[dict[str, str]] = []
                media_refs: list[dict[str, str]] = []
                for entry in msg.media:
                    signed = self._sign_or_stage_media_path(Path(entry))
                    if signed is not None:
                        urls.append({"url": signed["url"], "name": signed["name"]})
                        media_refs.append(
                            {
                                "scope": signed["scope"],
                                "path": signed["path"],
                                "name": signed["name"],
                            }
                        )
                if urls:
                    payload["media_urls"] = urls
                if media_refs:
                    persisted_payload["media_refs"] = media_refs
        finally:
            if outbound_token is not None:
                from terraagent.runtime.context import reset_terraagent_context

                reset_terraagent_context(outbound_token)
        self._try_append_webui_transcript(
            msg.chat_id,
            persisted_payload,
            sender_id=sender_id,
        )
        raw = json.dumps(payload, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" ")

    async def send_reasoning_delta(
        self,
        chat_id: str,
        delta: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Push one chunk of model reasoning. Mirrors ``send_delta`` shape so
        clients receive a stream that opens, updates in place, and closes —
        rendered above the active assistant bubble with a shimmer header
        until the matching ``reasoning_end`` arrives.
        """
        conns = list(self._subs.get(chat_id, ()))
        if not conns or not delta:
            return
        meta = metadata or {}
        body: dict[str, Any] = {
            "event": "reasoning_delta",
            "chat_id": chat_id,
            "text": delta,
        }
        stream_id = meta.get("_stream_id")
        if stream_id is not None:
            body["stream_id"] = stream_id
        self._try_append_webui_transcript(
            chat_id,
            body,
            sender_id=self._sender_id_from_metadata(meta),
        )
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" reasoning ")

    async def send_reasoning_end(
        self,
        chat_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Close the current reasoning stream segment for in-place renderers."""
        conns = list(self._subs.get(chat_id, ()))
        if not conns:
            return
        meta = metadata or {}
        body: dict[str, Any] = {
            "event": "reasoning_end",
            "chat_id": chat_id,
        }
        stream_id = meta.get("_stream_id")
        if stream_id is not None:
            body["stream_id"] = stream_id
        self._try_append_webui_transcript(
            chat_id,
            body,
            sender_id=self._sender_id_from_metadata(meta),
        )
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" reasoning_end ")

    async def send_delta(
        self,
        chat_id: str,
        delta: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        meta = metadata or {}
        is_end = bool(meta.get("_stream_end"))
        stream_id = meta.get("_stream_id")
        # Streamed report text carries inline ``assets/`` image refs
        # that must be rewritten to signed /api/media URLs. Buffer per stream so a
        # ``![..](..)`` split across deltas is only flushed once it closes.
        stream_key = str(stream_id) if stream_id is not None else chat_id
        sender = self._sender_id_from_metadata(meta)
        if is_end:
            remainder = self._stream_text_buffers.pop(stream_key, "")
            if remainder:
                rewritten = self._rewrite_stream_text(remainder, sender, chat_id)
                await self._emit_delta_frame(
                    chat_id,
                    rewritten,
                    stream_id,
                    meta,
                    is_end=False,
                    persisted_text=remainder,
                )
            await self._emit_delta_frame(chat_id, "", stream_id, meta, is_end=True)
            return

        buffered = self._stream_text_buffers.get(stream_key, "") + (delta or "")
        flush, hold = self._split_flushable_inline(buffered)
        self._stream_text_buffers[stream_key] = hold
        if not flush:
            return
        rewritten = self._rewrite_stream_text(flush, sender, chat_id)
        await self._emit_delta_frame(
            chat_id,
            rewritten,
            stream_id,
            meta,
            is_end=False,
            persisted_text=flush,
        )

    async def _emit_delta_frame(
        self,
        chat_id: str,
        text: str,
        stream_id: Any,
        meta: dict[str, Any],
        *,
        is_end: bool,
        persisted_text: str | None = None,
    ) -> None:
        """Build and fan out one ``delta``/``stream_end`` frame to subscribers."""
        conns = list(self._subs.get(chat_id, ()))
        if not conns:
            return
        if is_end:
            body: dict[str, Any] = {"event": "stream_end", "chat_id": chat_id}
        else:
            body = {"event": "delta", "chat_id": chat_id, "text": text}
        if stream_id is not None:
            body["stream_id"] = stream_id
        persisted_body = body
        if not is_end and persisted_text is not None:
            persisted_body = {**body, "text": persisted_text}
        self._try_append_webui_transcript(
            chat_id,
            persisted_body,
            sender_id=self._sender_id_from_metadata(meta),
        )
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" stream ")

    def _rewrite_stream_text(self, text: str, sender_id: str | None, chat_id: str) -> str:
        """Rewrite inline session media refs in streamed text under a bound context."""
        token = self._bind_outbound_terraagent_context(sender_id, chat_id)
        try:
            return self._rewrite_inline_session_media(text)
        finally:
            if token is not None:
                from terraagent.runtime.context import reset_terraagent_context

                reset_terraagent_context(token)

    @staticmethod
    def _split_flushable_inline(text: str) -> tuple[str, str]:
        """Split *text* into (flush, hold).

        ``hold`` keeps a trailing half-formed markdown image ref (``![``..)
        that has not closed yet, so the next delta can complete it before we
        rewrite/sign it. When the last ``![`` already forms a complete
        ``![alt](url)`` (or there is none), everything flushes.
        """
        idx = text.rfind("![")
        if idx == -1:
            return text, ""
        if _INLINE_MD_IMAGE_RE.match(text, idx):
            return text, ""
        return text[:idx], text[idx:]

    async def send_turn_end(
        self,
        chat_id: str,
        latency_ms: int | None = None,
        *,
        goal_state: dict[str, Any] | None = None,
        stop_reason: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Signal that the agent has fully finished processing the current turn."""
        conns = list(self._subs.get(chat_id, ()))
        if not conns:
            return
        body: dict[str, Any] = {"event": "turn_end", "chat_id": chat_id}
        if latency_ms is not None:
            body["latency_ms"] = int(latency_ms)
        if goal_state is not None:
            body["goal_state"] = goal_state
        if stop_reason:
            body["stop_reason"] = stop_reason
        self._try_append_webui_transcript(
            chat_id,
            body,
            sender_id=self._sender_id_from_metadata(metadata),
        )
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" turn_end ")

    async def send_goal_state(self, chat_id: str, blob: dict[str, Any]) -> None:
        """Push persisted goal-state snapshot for *chat_id* (multi-chat isolation)."""
        conns = list(self._subs.get(chat_id, ()))
        if not conns:
            return
        body = {"event": "goal_state", "chat_id": chat_id, "goal_state": blob}
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" goal_state ")

    async def send_goal_status(
        self,
        chat_id: str,
        status: str,
        *,
        started_at: float | None = None,
    ) -> None:
        """Notify subscribed clients that a turn started or finished (wall-clock hint)."""
        conns = list(self._subs.get(chat_id, ()))
        if not conns:
            return
        body: dict[str, Any] = {
            "event": "goal_status",
            "chat_id": chat_id,
            "status": status,
        }
        if status == "running" and started_at is not None:
            body["started_at"] = started_at
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" goal_status ")

    async def send_session_updated(self, chat_id: str, *, scope: str | None = None) -> None:
        """Notify clients that session metadata changed outside the main turn."""
        conns = list(self._subs.get(chat_id, ()))
        if not conns:
            return
        body: dict[str, Any] = {"event": "session_updated", "chat_id": chat_id}
        if scope:
            body["scope"] = scope
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" session_updated ")

    async def send_runtime_model_updated(
        self,
        *,
        model_name: Any,
        model_preset: Any = None,
    ) -> None:
        """Broadcast runtime model changes to every open websocket connection."""
        conns = list(self._conn_chats)
        if not conns or not isinstance(model_name, str) or not model_name.strip():
            return
        body: dict[str, Any] = {
            "event": "runtime_model_updated",
            "model_name": model_name.strip(),
        }
        if isinstance(model_preset, str) and model_preset.strip():
            body["model_preset"] = model_preset.strip()
        raw = json.dumps(body, ensure_ascii=False)
        for connection in conns:
            await self._safe_send_to(connection, raw, label=" runtime_model_updated ")
