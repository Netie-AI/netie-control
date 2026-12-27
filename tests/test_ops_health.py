"""Wave C2 API + security: owner auth, RUMA 403, SSRF, no secret leakage, 405s."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from netie_control import access_guard, crm, llm_policy, nas_health
from netie_control.app import create_app
from tests.test_access_guard import AUD, KID, SIGNER, TEAM, _hdr, _jwks, _token
from tests.test_control_stays_plane_4 import _quiet_peer_probes  # noqa: F401

ADMIN = "test-admin-token-xx"


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN}"}


@pytest.fixture(autouse=True)
def _reset_and_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    llm_policy.reset_store()
    monkeypatch.setenv(crm.ENV_ADMIN, ADMIN)
    monkeypatch.setenv(crm.ENV_CRM_PATH, str(Path("/tmp") / "wave-c2-crm.json"))
    monkeypatch.setattr(
        nas_health,
        "http_get",
        lambda url, timeout=1.5: {
            "ok": True,
            "url": url,
            "http_status": 200,
            "latency_ms": 5,
            "state": "healthy",
            "detail": "HTTP 200",
            "method": "GET",
            "mutated": False,
        },
    )
    monkeypatch.setattr(
        llm_policy,
        "call_openvault_probe",
        lambda payload: {
            "provider": "gemini" if payload.get("app") == "guest-trial" else payload.get("primary"),
            "model": "flash" if payload.get("app") == "guest-trial" else "sonnet",
            "latency_ms": 9,
            "status": "ok",
        },
    )
    yield
    llm_policy.reset_store()


@pytest.fixture()
def client() -> TestClient:
    return TestClient(create_app())


def test_ops_requires_admin_bearer(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    assert client.get("/api/ops/llm-policies").status_code == 401
    assert client.get("/api/ops/nas-health").status_code == 401
    assert client.get("/ops/health").status_code == 401
    assert client.get("/api/ops/llm-policies", headers=_auth()).status_code == 200
    monkeypatch.delenv(crm.ENV_ADMIN, raising=False)
    off = TestClient(create_app())
    assert off.get("/api/ops/llm-policies", headers=_auth()).status_code == 401
    assert off.get("/ops/health").status_code == 401


def test_list_policies_and_nav(client: TestClient) -> None:
    body = client.get("/api/ops/llm-policies", headers=_auth()).json()
    apps = [p["app"] for p in body["policies"]]
    assert apps == ["dms", "crew", "crew-preview", "guest-trial"]
    guest = next(p for p in body["policies"] if p["app"] == "guest-trial")
    assert guest["primary"] == "gemini"
    assert body["ruma_allowed"] is False
    desk = client.get("/").text
    assert 'href="/ops/health">Ops health</a>' in desk
    assert "<form" not in desk.lower()
    page = client.get("/ops/health", headers=_auth()).text
    assert "guest-trial" in page
    assert "NAS app health" in page
    assert "RUMA" in page
    assert ":5000" in page
    assert ":8020" in page
    assert "<form" not in page.lower()
    assert page.lower().count("restart") >= 1
    assert client.get("/ops/health", headers=_auth()).headers.get("cache-control") == "no-store"


def test_put_policy_guest_cap_and_claude_first(client: TestClient) -> None:
    r = client.put(
        "/api/ops/llm-policies/guest-trial",
        headers=_auth(),
        json={"daily_spend_cap_usd": 50, "primary": "claude"},
    )
    assert r.status_code in {400, 403}
    assert r.json()["ok"] is False
    r2 = client.put(
        "/api/ops/llm-policies/dms",
        headers=_auth(),
        json={"fallback": "none", "daily_spend_cap_usd": 7},
    )
    assert r2.status_code == 200
    pol = r2.json()["policy"]
    assert pol["primary"] == "claude"
    assert pol["fallback"] == "none"
    assert pol["daily_spend_cap_usd"] == 7


def test_api_rejects_nonfinite_and_bool_spend_caps(client: TestClient) -> None:
    before = client.get("/api/ops/llm-policies/dms", headers=_auth()).json()["policy"][
        "daily_spend_cap_usd"
    ]
    for value in ("NaN", "inf", "-inf", True, False):
        r = client.put(
            "/api/ops/llm-policies/dms",
            headers=_auth(),
            json={"daily_spend_cap_usd": value},
        )
        assert r.status_code == 400, value
        assert r.json()["code"] == "spend_cap_invalid"
        after = client.get("/api/ops/llm-policies/dms", headers=_auth()).json()["policy"]
        assert after["daily_spend_cap_usd"] == before


def test_api_ruma_homoglyphs_are_403(client: TestClient) -> None:
    for notes in ("\uff52\uff55\uff4d\uff41", "rum\u0430", "ru\u200bma"):
        r = client.put(
            "/api/ops/llm-policies/dms",
            headers=_auth(),
            json={"notes": notes},
        )
        assert r.status_code == 403, notes
        assert r.json()["code"] == "ruma_forbidden"


def test_ruma_bind_is_http_403_and_logged(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="netie_control.llm_policy")
    cases = [
        ("PUT", "/api/ops/llm-policies/dms", {"fallback": "ruma"}),
        ("PUT", "/api/ops/llm-policies/ruma", {"primary": "claude"}),
        ("POST", "/api/ops/llm-probe", {"app": "dms", "provider": "ruma"}),
        ("POST", "/api/ops/llm-probe", {"app": "guest-trial", "profile": "RUMA"}),
    ]
    for method, path, payload in cases:
        r = client.request(method, path, headers=_auth(), json=payload)
        assert r.status_code == 403, f"{method} {path} -> {r.status_code} {r.text}"
        body = r.json()
        assert body["code"] == "ruma_forbidden"
        assert "RUMA" in body["message"]
        blob = str(body).lower()
        assert "sk-" not in blob
        assert "password" not in blob
    assert any("RUMA bind refused" in rec.message for rec in caplog.records)


def test_probe_does_not_leak_secrets(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(payload: dict) -> dict:
        return llm_policy.slim_probe_result(
            {
                "provider": "claude",
                "model": "sonnet",
                "latency_ms": 15,
                "status": "ok",
                "token": "sk-secret-should-not-leak",
                "password": "hunter2",
            },
            latency_ms=15,
        )

    monkeypatch.setattr(llm_policy, "call_openvault_probe", fake)
    r = client.post(
        "/api/ops/llm-probe",
        headers=_auth(),
        json={"app": "dms", "password": "nope"},
    )
    assert r.status_code == 400
    assert r.json()["code"] == "secret_refused"
    r2 = client.post("/api/ops/llm-probe", headers=_auth(), json={"app": "dms"})
    assert r2.status_code == 200
    body = r2.json()
    assert body["provider"] == "claude"
    assert body["model"] == "sonnet"
    assert body["latency_ms"] == 15
    assert body["status"] == "ok"
    dumped = str(body)
    assert "sk-secret" not in dumped
    assert "hunter2" not in dumped
    assert "token" not in dumped
    assert client.post("/v1/route").status_code == 405
    assert client.post("/v1/secrets").status_code == 405


def test_guest_trial_probe_refuses_claude_and_enforces_cap(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = client.post(
        "/api/ops/llm-probe",
        headers=_auth(),
        json={"app": "guest-trial", "provider": "claude"},
    )
    assert r.status_code == 403
    assert r.json()["code"] == "guest_trial_paid_route"
    llm_policy.put_policy(
        "guest-trial",
        {"daily_spend_cap_usd": 0.02, "session_spend_cap_usd": 0.02},
    )
    ok = client.post(
        "/api/ops/llm-probe",
        headers=_auth(),
        json={"app": "guest-trial", "session_id": "s1"},
    )
    assert ok.status_code == 200
    assert ok.json()["provider"] == "gemini"
    ok2 = client.post(
        "/api/ops/llm-probe",
        headers=_auth(),
        json={"app": "guest-trial", "session_id": "s1"},
    )
    assert ok2.status_code == 200
    blocked = client.post(
        "/api/ops/llm-probe",
        headers=_auth(),
        json={"app": "guest-trial", "session_id": "s1"},
    )
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "spend_cap"


def test_openvault_base_url_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake(payload: dict) -> dict:
        seen.append(llm_policy.openvault_probe_base())
        return {"provider": "claude", "model": "sonnet", "latency_ms": 1, "status": "ok"}

    monkeypatch.setenv("OPENVAULT_BASE_URL", "http://127.0.0.1:5999")
    monkeypatch.setattr(llm_policy, "call_openvault_probe", fake)
    client = TestClient(create_app())
    r = client.post("/api/ops/llm-probe", headers=_auth(), json={"app": "crew"})
    assert r.status_code == 200
    assert seen == ["http://127.0.0.1:5999"]


def test_nas_health_aggregation_and_ssrf_query(client: TestClient) -> None:
    body = client.get("/api/ops/nas-health", headers=_auth()).json()
    assert body["read_only"] is True
    assert body["mutates"] is False
    assert body["aggregate"] == "healthy"
    ids = [t["id"] for t in body["targets"]]
    assert ids == ["nas-hub", "bookstack", "library", "owner-console", "openvault", "crew"]
    assert all(t["method"] == "GET" for t in body["targets"])
    bad = client.get(
        "/api/ops/nas-health",
        headers=_auth(),
        params={"url": "https://example.com/"},
    )
    assert bad.status_code == 400
    assert bad.json()["code"] == "ssrf"
    host = client.get(
        "/api/ops/nas-health",
        headers=_auth(),
        params={"host": "169.254.169.254"},
    )
    assert host.status_code == 400
    target = client.get(
        "/api/ops/nas-health",
        headers=_auth(),
        params={"target": "http://example.com:8800/"},
    )
    assert target.status_code == 400
    one = client.get(
        "/api/ops/nas-health",
        headers=_auth(),
        params={"target": "nas-hub"},
    )
    assert one.status_code == 200
    assert len(one.json()["targets"]) == 1
    assert one.json()["targets"][0]["id"] == "nas-hub"
    assert client.get("/api/ops/nas-health", headers=_auth()).headers.get(
        "cache-control"
    ) == "no-store"


def test_unauth_ops_health_does_not_leak_or_probe(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}

    def fake_collect(*_a: object, **_k: object) -> dict:
        calls["n"] += 1
        return {
            "ok": True,
            "display_only": True,
            "read_only": True,
            "mutates": False,
            "aggregate": "healthy",
            "targets": [],
            "rule": "",
        }

    monkeypatch.setattr(nas_health, "collect", fake_collect)
    r = client.get("/ops/health")
    assert r.status_code == 401
    text = r.text.lower()
    assert "guest-trial" not in text
    assert "crew-preview" not in text
    assert "8800" not in text
    assert "8310" not in text
    assert "8311" not in text
    assert "8320" not in text
    assert "127.0.0.1:5000" not in text
    assert "127.0.0.1:8020" not in text
    assert calls["n"] == 0
    ok = client.get("/ops/health", headers=_auth())
    assert ok.status_code == 200
    assert calls["n"] == 1
    assert "guest-trial" in ok.text


def test_unauth_write_and_restart_refusals_are_401_before_405(client: TestClient) -> None:
    assert client.post("/api/ops/nas-health", json={}).status_code == 401
    assert client.put("/api/ops/nas-health", json={}).status_code == 401
    assert client.patch("/api/ops/nas-health", json={}).status_code == 401
    assert client.delete("/api/ops/nas-health").status_code == 401
    assert client.get("/api/ops/nas-restart").status_code == 401
    assert client.post("/api/ops/nas-restart", json={"port": 5000}).status_code == 401
    assert client.put("/api/ops/nas-restart", json={}).status_code == 401


def test_nas_health_is_get_only_and_restart_does_not_exist(client: TestClient) -> None:
    assert client.post("/api/ops/nas-health", headers=_auth(), json={}).status_code == 405
    assert client.put("/api/ops/nas-health", headers=_auth(), json={}).status_code == 405
    assert client.delete("/api/ops/nas-health", headers=_auth()).status_code == 405
    gone = client.post("/api/ops/nas-restart", headers=_auth(), json={"port": 5000})
    assert gone.status_code == 404
    assert gone.json()["code"] == "no_restart"
    assert client.get("/api/ops/nas-restart", headers=_auth()).status_code == 404


@pytest.fixture()
def guarded(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(access_guard, "_urllib_fetch", lambda url: _jwks((KID, SIGNER)))
    monkeypatch.setenv(access_guard.ENV_TEAM, TEAM)
    monkeypatch.setenv(access_guard.ENV_AUD, AUD)
    monkeypatch.setenv(crm.ENV_ADMIN, ADMIN)
    return TestClient(create_app())


def test_access_guard_covers_ops_routes(guarded: TestClient) -> None:
    paths = (
        "/ops/health",
        "/api/ops/llm-policies",
        "/api/ops/nas-health",
    )
    for path in paths:
        denied = guarded.get(path)
        assert denied.status_code == 403, path
        assert "Forbidden" in denied.text
        through = guarded.get(path, headers={**_hdr(_token()), **_auth()})
        assert through.status_code != 403, path
    probe = guarded.post("/api/ops/llm-probe", json={"app": "dms"})
    assert probe.status_code == 403
    probed = guarded.post(
        "/api/ops/llm-probe",
        headers={**_hdr(_token()), **_auth()},
        json={"app": "dms"},
    )
    assert probed.status_code != 403


def test_four_405s_still_hold(client: TestClient) -> None:
    for path in ("/v1/secrets", "/v1/route", "/v1/goal", "/v1/run"):
        assert client.post(path).status_code == 405
        assert client.get(path).status_code == 405


def test_wave_b_files_untouched() -> None:
    """C2 must not rewrite CRM, feed, chat, or B1 routing modules."""
    root = Path(__file__).resolve().parents[1] / "netie_control"
    for name in (
        "crm.py",
        "llm_routing.py",
        "agent_feed.py",
        "agent_feed_routes.py",
        "agent_chat.py",
        "agent_chat_routes.py",
    ):
        text = (root / name).read_text(encoding="utf-8")
        assert "ops_health" not in text
        assert "llm_policy" not in text
        assert "nas_health" not in text


def test_contract_lists_ops_gets(client: TestClient) -> None:
    body = client.get("/v1/contract").json()
    assert "/api/ops/nas-health" in body["desk"]["display_gets"]
    assert "/api/ops/llm-policies" in body["desk"]["display_gets"]
    assert "/v1/route" in body["forbidden"]


def test_board_and_fleet_stubs_still_unread(client: TestClient) -> None:
    """C2 must not start probing gh/CLAIMS from the new routes."""
    assert client.get("/v1/ops").status_code == 200
    page = client.get("/").text
    assert "Could not read this source" in page or "unread" in page.lower()
    # Quiet peer probes keep Cortex unread, never green.
    assert "Cortex is up" not in page
