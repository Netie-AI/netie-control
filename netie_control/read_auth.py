"""Bearer (or existing admin/agent token) on read routes beyond direct loopback.

Direct loopback (peer 127.0.0.1 / ::1 / localhost, no forwarded headers) stays
open so local desk, agents, and tests keep working without extra env.

Any forwarded / tunnel header means the peer is not the caller: fail closed.
When Cloudflare Access is configured, AccessGuard is the outer check and this
middleware defers to it. Otherwise a request that is not direct loopback needs
NETIE_CONTROL_READ_TOKEN, NETIE_CONTROL_ADMIN_TOKEN, or NETIE_CONTROL_AGENT_TOKEN.
Unset tokens and a non-loopback caller is 401 (fail closed). The token is never
echoed.
"""

from __future__ import annotations

import base64
import os
import secrets
from typing import Any

from netie_control import access_guard

ENV_READ = "NETIE_CONTROL_READ_TOKEN"
ENV_ADMIN = "NETIE_CONTROL_ADMIN_TOKEN"
ENV_AGENT = "NETIE_CONTROL_AGENT_TOKEN"
ADMIN_HEADER = b"x-netie-admin"
MIN_TOKEN_LEN = 16
PUBLIC_PATHS = frozenset({"/healthz", "/favicon.ico"})
LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"})
FORWARD_HEADERS = frozenset({
    b"x-forwarded-for",
    b"x-forwarded-host",
    b"x-forwarded-proto",
    b"x-forwarded-port",
    b"x-real-ip",
    b"x-original-forwarded-for",
    b"cf-connecting-ip",
    b"cf-ray",
    b"true-client-ip",
    b"forwarded",
    b"via",
})
DENY_BODY = b"401 Unauthorized: authentication required\n"


def configured_tokens(environ: Any = None) -> tuple[str, ...]:
    """Tokens that may authenticate a non-loopback caller. Empty means none are on."""
    env = os.environ if environ is None else environ
    out: list[str] = []
    for name in (ENV_READ, ENV_ADMIN, ENV_AGENT):
        val = (env.get(name) or "").strip()
        if len(val) >= MIN_TOKEN_LEN:
            out.append(val)
    return tuple(out)


def _peer_host(scope: Any) -> str:
    client = scope.get("client")
    if not client:
        return ""
    host = client[0] if isinstance(client, (list, tuple)) and client else ""
    if not isinstance(host, str):
        return ""
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host


def has_forwarded_headers(scope: Any) -> bool:
    for key, _value in scope.get("headers") or []:
        if key.lower() in FORWARD_HEADERS:
            return True
    return False


def is_direct_loopback(scope: Any) -> bool:
    """True only for a local peer with no proxy/tunnel headers. Fail closed otherwise."""
    if has_forwarded_headers(scope):
        return False
    return _peer_host(scope) in LOOPBACK_PEERS


def presented_token(scope: Any) -> str:
    """Bearer, Basic password, or x-netie-admin. Never logs the value."""
    auth = b""
    admin = b""
    for key, value in scope.get("headers") or []:
        low = key.lower()
        if low == b"authorization":
            auth = value
        elif low == ADMIN_HEADER:
            admin = value
    if admin:
        try:
            return admin.decode("ascii").strip()
        except UnicodeDecodeError:
            return ""
    if not auth:
        return ""
    try:
        raw = auth.decode("ascii").strip()
    except UnicodeDecodeError:
        return ""
    kind, _, rest = raw.partition(" ")
    kind_l = kind.lower()
    token = rest.strip()
    if kind_l == "bearer":
        return token
    if kind_l == "basic" and token:
        try:
            decoded = base64.b64decode(token.encode("ascii"), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return ""
        if ":" not in decoded:
            return ""
        return decoded.split(":", 1)[1]
    return ""


def token_ok(got: str, want: tuple[str, ...]) -> bool:
    if not got or not want:
        return False
    for token in want:
        if len(got) == len(token) and secrets.compare_digest(got, token):
            return True
    return False


def is_public_path(path: str) -> bool:
    return path in PUBLIC_PATHS


class ReadAuth:
    """Pure ASGI. Installed always. Defers when AccessGuard is the outer check."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.access_on = access_guard.config_from_env() is not None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        kind = scope.get("type")
        if kind not in ("http", "websocket") or self.access_on:
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if is_public_path(path):
            await self.app(scope, receive, send)
            return
        if is_direct_loopback(scope):
            await self.app(scope, receive, send)
            return
        if token_ok(presented_token(scope), configured_tokens()):
            await self.app(scope, receive, send)
            return
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(DENY_BODY)).encode()),
                (b"cache-control", b"no-store"),
                (b"www-authenticate", b'Bearer realm="Netie Control"'),
                (b"www-authenticate", b'Basic realm="Netie Control"'),
            ],
        })
        await send({"type": "http.response.body", "body": DENY_BODY})
