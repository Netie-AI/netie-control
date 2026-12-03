"""Cloudflare Access JWT check at the origin. Off unless configured. Ticket 3.1.

PLAN.md 1.1: "The origin gateway also checks the Access JWT header, so a leaked tunnel
hostname still fails." Cloudflare Access sits in front of the tunnel; this guard makes
the origin refuse any request that did not pass through it.

Off by default. On only when BOTH CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD are set.
Exactly one set is a misconfiguration and startup refuses: a half-on guard reads as
protected while it is not.

When on, every route except /healthz needs header Cf-Access-Jwt-Assertion:
RS256 against the team's public signing certs, aud contains CF_ACCESS_AUD, iss is the
team domain, exp and nbf checked with a small leeway. Anything else is 403 with a plain
reason. The token is never echoed and no stack trace leaves.

The cert fetch is the only non-loopback call this module makes, fixed to
https://<team>.cloudflareaccess.com/cdn-cgi/access/certs, cached with a TTL. If the
certs cannot be read the request is denied and the reason says so (fail closed).

Holds no key material: the certs are Cloudflare's PUBLIC signing certs, read at runtime.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from collections.abc import Callable
from typing import Any

import jwt
from starlette.concurrency import run_in_threadpool

ENV_TEAM = "CF_ACCESS_TEAM_DOMAIN"
ENV_AUD = "CF_ACCESS_AUD"
HEADER = b"cf-access-jwt-assertion"
OPEN_PATHS = frozenset({"/healthz"})
LEEWAY_S = 30
CERTS_TTL_S = 600
FETCH_TIMEOUT_S = 5.0
FETCH_MAX_BYTES = 256 * 1024

_TEAM_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com$")


class AccessConfigError(RuntimeError):
    """Raised at startup when the guard is half-configured or the team domain is bad."""


class CertsUnreadable(Exception):
    """The team's signing certs could not be fetched or parsed. Callers deny."""


def team_host(raw: str) -> str:
    """Normalise CF_ACCESS_TEAM_DOMAIN to '<team>.cloudflareaccess.com'.

    Accepts 'team', 'team.cloudflareaccess.com' or 'https://team.cloudflareaccess.com/'.
    Anything that is not a cloudflareaccess.com host refuses, so the cert URL stays fixed.
    """
    host = raw.strip().lower()
    for prefix in ("https://", "http://"):
        host = host.removeprefix(prefix)
    host = host.rstrip("/")
    if "." not in host:
        host = f"{host}.cloudflareaccess.com"
    if not _TEAM_HOST.match(host):
        raise AccessConfigError(
            f"{ENV_TEAM} must name a <team>.cloudflareaccess.com team domain; got {raw!r}"
        )
    return host


def config_from_env(environ: Any = None) -> tuple[str, str] | None:
    """(team_host, aud) when both env vars are set, None when neither is.

    Exactly one set raises AccessConfigError: no half-on.
    """
    env = os.environ if environ is None else environ
    team = (env.get(ENV_TEAM) or "").strip()
    aud = (env.get(ENV_AUD) or "").strip()
    if not team and not aud:
        return None
    if not team or not aud:
        missing = ENV_TEAM if not team else ENV_AUD
        present = ENV_AUD if not team else ENV_TEAM
        raise AccessConfigError(
            f"Cloudflare Access guard half-configured: {present} is set but {missing} is "
            f"not. Set both to turn the guard on, or unset both to turn it off."
        )
    return team_host(team), aud


def _urllib_fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S) as resp:
        body = resp.read(FETCH_MAX_BYTES + 1)
    if len(body) > FETCH_MAX_BYTES:
        raise CertsUnreadable("cert response larger than expected")
    return body


class CertCache:
    """The team's JWKS, fetched from one fixed URL and kept for CERTS_TTL_S.

    A failed fetch is never cached as success and never falls back to a stale set:
    the caller denies. `fetch` is injectable so tests serve certs from a stub.
    """

    def __init__(
        self,
        host: str,
        *,
        fetch: Callable[[str], bytes] | None = None,
        ttl_s: float = CERTS_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.url = f"https://{host}/cdn-cgi/access/certs"
        self._fetch = fetch or _urllib_fetch
        self._ttl_s = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str, Any] = {}
        self._at: float | None = None

    def keys(self) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            if self._at is not None and now - self._at < self._ttl_s:
                return self._keys
            try:
                raw = self._fetch(self.url)
                data = json.loads(raw)
                jwks = jwt.PyJWKSet.from_dict(data)
            except Exception as exc:  # noqa: BLE001 - any failure is the same answer: deny
                self._keys, self._at = {}, None
                raise CertsUnreadable(type(exc).__name__) from None
            found = {
                k.key_id: k.key
                for k in jwks.keys
                if k.key_id and k.key_type == "RSA"
            }
            if not found:
                self._keys, self._at = {}, None
                raise CertsUnreadable("no RSA signing keys with a kid")
            self._keys, self._at = found, now
            return found


_ERRORS: tuple[tuple[type[Exception], str], ...] = (
    (jwt.ExpiredSignatureError, "token expired"),
    (jwt.ImmatureSignatureError, "token not yet valid"),
    (jwt.InvalidAudienceError, "token audience does not match this application"),
    (jwt.InvalidIssuerError, "token issuer is not this team"),
    (jwt.InvalidSignatureError, "token signature does not verify"),
    (jwt.MissingRequiredClaimError, "token is missing a required claim"),
    (jwt.InvalidAlgorithmError, "token algorithm is not RS256"),
    (jwt.DecodeError, "token is malformed"),
)


class AccessGuard:
    """Pure ASGI middleware. Installed only when config_from_env() returns a config."""

    def __init__(self, app: Any, *, host: str, aud: str, certs: CertCache | None = None) -> None:
        self.app = app
        self.aud = aud
        self.issuer = f"https://{host}"
        self.certs = certs or CertCache(host)

    def verify(self, token: str) -> str | None:
        """None when the token is good, otherwise a plain reason. Never includes the token."""
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            return "token is malformed"
        if header.get("alg") != "RS256":
            return "token algorithm is not RS256"
        kid = header.get("kid")
        try:
            keys = self.certs.keys()
        except CertsUnreadable:
            return f"Access signing certs unreadable from {self.certs.url}; denying (fail closed)"
        key = keys.get(kid) if isinstance(kid, str) else None
        if key is None:
            return "token signing key is not one of this team's certs"
        try:
            jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                audience=self.aud,
                issuer=self.issuer,
                leeway=LEEWAY_S,
                options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            for cls, reason in _ERRORS:
                if isinstance(exc, cls):
                    return reason
            return "token rejected"
        return None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        kind = scope.get("type")
        if kind not in ("http", "websocket") or scope.get("path", "") in OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        values = [v for k, v in scope.get("headers") or [] if k.lower() == HEADER]
        if not values:
            reason: str | None = "missing Cf-Access-Jwt-Assertion header"
        elif len(values) > 1:
            reason = "more than one Cf-Access-Jwt-Assertion header"
        else:
            try:
                token = values[0].decode("ascii").strip()
            except UnicodeDecodeError:
                token = ""
            if not token:
                reason = "token is malformed"
            else:
                try:
                    reason = await run_in_threadpool(self.verify, token)
                except Exception:  # noqa: BLE001 - never leak a trace; a surprise denies
                    reason = "token rejected"
        if reason is None:
            await self.app(scope, receive, send)
            return
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = f"403 Forbidden: Cloudflare Access check failed: {reason}\n".encode()
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
            ],
        })
        await send({"type": "http.response.body", "body": body})
