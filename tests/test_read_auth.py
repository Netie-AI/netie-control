"""Read routes require a bearer beyond direct loopback. Fail closed."""

from __future__ import annotations

import base64
import re

import pytest
from fastapi.testclient import TestClient

from netie_control import access_guard, agent_feed, imprint, read_auth, sources
from netie_control.app import create_app
from netie_control.sources import Reading
from tests.test_access_guard import AUD, KID, SIGNER, TEAM, _hdr, _jwks, _token

REMOTE = ("203.0.113.9", 50000)
LOOPBACK = ("127.0.0.1", 50000)
READ_TOKEN = "read-token-16chars"
ADMIN_TOKEN = "admin-token-16chars"
AGENT_TOKEN = "agent-token-16chars"
AUTH_ENV = (
    read_auth.ENV_READ,
    read_auth.ENV_ADMIN,
    read_auth.ENV_AGENT,
    access_guard.ENV_TEAM,
    access_guard.ENV_AUD,
)


@pytest.fixture(autouse=True)
def _quiet_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def unread(*_a: object, **_k: object) -> Reading:
        return Reading.unreachable("test", "test: quiet")

    for name in (
        "cortex_view",
        "openvault_view",
        "estate_gate",
        "board",
        "crew_belt_view",
        "crew_health_view",
        "crew_talk_view",
        "kb_view",
        "kb_search",
        "kb_show",
        "fleet_view",
        "claude_pads_view",
        "desktop_surfaces_view",
        "sidecar_view",
        "sidecar_plans_view",
        "sidecar_prompts_view",
        "sidecar_fetch_view",
        "ops_view",
        "pickup_view",
        "coordinate_view",
        "you_desk",
        "claims_board",
        "runtime_view",
        "launchers_view",
    ):
        if hasattr(sources, name):
            monkeypatch.setattr(sources, name, unread)
    monkeypatch.setattr(
        agent_feed,
        "collect_feed",
        lambda **k: {
            "ok": True,
            "display_only": True,
            "events": [],
            "sources": [],
            "count": 0,
            "pending_approvals": 0,
        },
    )


@pytest.fixture(autouse=True)
def _default_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in AUTH_ENV:
        monkeypatch.delenv(name, raising=False)


def _remote() -> TestClient:
    return TestClient(create_app(), client=REMOTE)


def _loopback() -> TestClient:
    return TestClient(create_app(), client=LOOPBACK)


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def _http_routes(app) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(path: str | None, methods: object) -> None:
        if not path or not methods:
            return
        for method in sorted(methods):
            if method in {"HEAD", "OPTIONS"}:
                continue
            key = (method, path)
            if key in seen:
                continue
            seen.add(key)
            rows.append(key)

    def walk(route: object) -> None:
        add(getattr(route, "path", None), getattr(route, "methods", None))
        inner = getattr(route, "original_router", None)
        if inner is not None:
            for child in getattr(inner, "routes", []) or []:
                walk(child)

    for route in app.routes:
        walk(route)
    return rows


def test_loopback_read_routes_stay_open_with_default_env() -> None:
    client = _loopback()
    for path in ("/v1/state", "/v1/board", "/api/agent-feed"):
        r = client.get(path)
        assert r.status_code == 200, path


def test_named_read_routes_deny_non_loopback_with_default_env() -> None:
    client = _remote()
    for path in ("/v1/state", "/v1/board", "/api/agent-feed", "/api/agent-feed/stream"):
        r = client.get(path)
        assert r.status_code in (401, 403), path
        assert "authentication required" in r.text
        assert r.headers.get("cache-control") == "no-store"


def test_non_public_routes_deny_non_loopback_with_default_env() -> None:
    """Every non-public route as a non-loopback client (203.0.113.9), default env."""
    app = create_app()
    client = TestClient(app, client=REMOTE)
    checked: list[str] = []
    for method, path in _http_routes(app):
        if read_auth.is_public_path(path):
            continue
        url = _concrete(path)
        r = client.request(method, url)
        assert r.status_code in (401, 403), f"{method} {url} -> {r.status_code} {r.text[:80]}"
        assert READ_TOKEN not in r.text
        checked.append(f"{method} {url}")
    assert any(row.endswith("/v1/state") for row in checked)
    assert any(row.endswith("/v1/board") for row in checked)
    assert any("/api/agent-feed" in row for row in checked)
    assert len(checked) >= 20


def test_public_routes_open_from_non_loopback() -> None:
    client = _remote()
    assert client.get("/healthz").status_code == 200
    assert client.get("/favicon.ico").status_code == 204


def test_forwarded_loopback_peer_is_not_loopback() -> None:
    client = TestClient(create_app(), client=LOOPBACK)
    r = client.get("/v1/state", headers={"X-Forwarded-For": "203.0.113.9"})
    assert r.status_code in (401, 403)
    r2 = client.get("/v1/board", headers={"CF-Connecting-IP": "198.51.100.10"})
    assert r2.status_code in (401, 403)
    r3 = client.get("/api/agent-feed", headers={"Via": "1.1 edge"})
    assert r3.status_code in (401, 403)


def test_spoofed_forwarded_loopback_still_denied() -> None:
    client = TestClient(create_app(), client=LOOPBACK)
    r = client.get("/v1/state", headers={"X-Forwarded-For": "127.0.0.1"})
    assert r.status_code in (401, 403)


@pytest.mark.parametrize("env_name,token", [
    (read_auth.ENV_READ, READ_TOKEN),
    (read_auth.ENV_ADMIN, ADMIN_TOKEN),
    (read_auth.ENV_AGENT, AGENT_TOKEN),
])
def test_non_loopback_accepts_configured_bearer(
    monkeypatch: pytest.MonkeyPatch, env_name: str, token: str
) -> None:
    monkeypatch.setenv(env_name, token)
    client = _remote()
    headers = {"Authorization": f"Bearer {token}"}
    for path in ("/v1/state", "/v1/board", "/api/agent-feed"):
        r = client.get(path, headers=headers)
        assert r.status_code == 200, path
        assert token not in r.text


def test_non_loopback_accepts_admin_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(read_auth.ENV_ADMIN, ADMIN_TOKEN)
    client = _remote()
    r = client.get("/v1/state", headers={"x-netie-admin": ADMIN_TOKEN})
    assert r.status_code == 200
    assert ADMIN_TOKEN not in r.text


def test_non_loopback_accepts_basic_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(read_auth.ENV_READ, READ_TOKEN)
    blob = base64.b64encode(f"op:{READ_TOKEN}".encode()).decode("ascii")
    client = _remote()
    r = client.get("/v1/state", headers={"Authorization": f"Basic {blob}"})
    assert r.status_code == 200
    assert READ_TOKEN not in r.text


def test_wrong_or_short_token_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(read_auth.ENV_READ, READ_TOKEN)
    client = _remote()
    wrong = client.get("/v1/state", headers={"Authorization": "Bearer not-the-read-token"})
    assert wrong.status_code in (401, 403)
    assert READ_TOKEN not in wrong.text
    assert "not-the-read-token" not in wrong.text
    monkeypatch.setenv(read_auth.ENV_READ, "short-token")
    short = TestClient(create_app(), client=REMOTE).get(
        "/v1/state", headers={"Authorization": "Bearer short-token"}
    )
    assert short.status_code in (401, 403)


def test_access_on_still_owns_the_outer_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(access_guard.ENV_TEAM, TEAM)
    monkeypatch.setenv(access_guard.ENV_AUD, AUD)
    monkeypatch.setattr(access_guard, "_urllib_fetch", lambda url: _jwks((KID, SIGNER)))
    monkeypatch.setattr(imprint, "read", lambda: {"commit": "test", "source": "test"})
    on = TestClient(create_app(), client=REMOTE)
    denied = on.get("/v1/state")
    assert denied.status_code == 403
    assert "Cf-Access-Jwt-Assertion" in denied.text
    allowed = on.get("/v1/state", headers=_hdr(_token()))
    assert allowed.status_code == 200


def test_desk_js_sends_stored_bearer() -> None:
    page = _loopback().get("/").text
    assert "function deskToken" in page
    assert "netie-admin-bearer" in page
    assert "netie-chat-bearer" in page
    assert "netie-control-bearer" in page
    assert "nativeFetch" in page
    assert 'fetch("/v1/board")' in page
    assert 'fetch("/api/agent-feed"' in page
    assert 'new EventSource("/api/agent-feed/stream" + feedQuery())' in page
    assert "function startFeedFetchStream" in page
    assert "if (deskToken()) { startFeedFetchStream(gen); return; }" in page


def test_is_direct_loopback_fails_closed_on_missing_peer() -> None:
    assert read_auth.is_direct_loopback({"type": "http", "headers": [], "client": None}) is False
    assert read_auth.is_direct_loopback({"type": "http", "headers": [], "client": ("testclient", 1)}) is False
    assert read_auth.is_direct_loopback({"type": "http", "headers": [], "client": LOOPBACK}) is True
    assert read_auth.is_direct_loopback({
        "type": "http",
        "headers": [(b"x-forwarded-for", b"1.2.3.4")],
        "client": LOOPBACK,
    }) is False
