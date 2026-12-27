"""Wave C1 governed NAS / MSI PC actions: unit, API, safety, Crew confirm."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from netie_control import access_guard, devices
from netie_control.app import create_app
from tests.test_access_guard import AUD, KID, SIGNER, TEAM, _hdr, _jwks, _token
from tests.test_control_stays_plane_4 import _quiet_peer_probes  # noqa: F401

ADMIN = "test-admin-token-xx"


class FakeCrew:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.mint = True
        self.mint_id = "cnf_test1"
        self.offline = False
        self.decide_status = 200
        self.get_body: dict[str, Any] = {"computers": [], "ok": True}

    def __call__(
        self, method: str, url: str, body: dict[str, Any] | None
    ) -> tuple[int, Any, str]:
        self.calls.append((method, url, body))
        if self.offline:
            return 0, None, "unreachable: test"
        if method == "POST" and url.endswith("/crew/confirms"):
            if self.mint:
                return 201, {"id": self.mint_id}, "HTTP 201"
            return 404, None, "HTTP 404"
        if method == "POST" and "/crew/confirms/" in url:
            return self.decide_status, {"ok": True}, "HTTP 200"
        if method == "GET":
            return 200, dict(self.get_body), "HTTP 200"
        return 200, {"ok": True}, "HTTP 200"


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "devices.json"
    monkeypatch.setenv(devices.ENV_STORE, str(path))
    monkeypatch.setenv(devices.ENV_ADMIN, ADMIN)
    monkeypatch.delenv(devices.ENV_CREW, raising=False)
    monkeypatch.delenv(devices.ENV_CREW_FALLBACK, raising=False)
    devices.set_http(None)
    yield path
    devices.set_http(None)


@pytest.fixture()
def client(store: Path) -> TestClient:
    return TestClient(create_app())


@pytest.fixture()
def crew(monkeypatch: pytest.MonkeyPatch, store: Path) -> FakeCrew:
    fake = FakeCrew()
    monkeypatch.setenv(devices.ENV_CREW, "http://127.0.0.1:8020")
    devices.set_http(fake)
    return fake


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN}"}


def _create(
    client: TestClient,
    *,
    target: str = "nas",
    action: str = "status",
    extra: dict[str, Any] | None = None,
) -> Any:
    payload = {
        "target_id": target,
        "action": action,
        "rationale": "owner check of the box",
        "requested_by": "jian",
        "parameters": {},
    }
    if extra:
        payload.update(extra)
    return client.post("/v1/devices/actions", headers=_auth(), json=payload)


# --- auth ------------------------------------------------------------------------------


def test_owner_desk_off_when_token_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(devices.ENV_ADMIN, raising=False)
    monkeypatch.setenv(devices.ENV_STORE, str(tmp_path / "devices.json"))
    client = TestClient(create_app())
    page = client.get("/devices")
    assert page.status_code == 401
    assert "Owner device desk is off" in page.text
    assert client.get("/v1/devices").status_code == 401
    assert client.post("/v1/devices/actions", json={"target_id": "nas"}).status_code == 401
    assert client.get("/").status_code == 200
    assert client.post("/v1/run").status_code == 405
    assert client.post("/v1/secrets").status_code == 405


def test_device_routes_need_bearer(client: TestClient) -> None:
    assert client.get("/v1/devices").status_code == 401
    assert client.get("/v1/devices/actions").status_code == 401
    assert client.get("/v1/devices/audit").status_code == 401
    bad = client.get("/v1/devices", headers={"Authorization": "Bearer not-the-owner-token"})
    assert bad.status_code == 401
    assert ADMIN not in bad.text
    assert "not-the-owner-token" not in bad.text


def test_access_guard_on_rejects_device_write_without_jwt(
    monkeypatch: pytest.MonkeyPatch, store: Path
) -> None:
    monkeypatch.setenv(access_guard.ENV_TEAM, TEAM)
    monkeypatch.setenv(access_guard.ENV_AUD, AUD)
    monkeypatch.setattr(access_guard, "_urllib_fetch", lambda url: _jwks((KID, SIGNER)))
    on = TestClient(create_app())
    r = on.post(
        "/v1/devices/actions",
        headers=_auth(),
        json={"target_id": "nas", "action": "status", "rationale": "x", "requested_by": "y"},
    )
    assert r.status_code == 403
    assert "missing Cf-Access-Jwt-Assertion" in r.text
    assert ADMIN not in r.text
    ok = on.get("/v1/devices", headers={**_auth(), **_hdr(_token())})
    assert ok.status_code == 200


# --- listing + create ------------------------------------------------------------------


def test_lists_registered_targets_and_named_absence(client: TestClient) -> None:
    blob = client.get("/v1/devices", headers=_auth()).json()
    ids = {row["id"] for row in blob["targets"]}
    assert ids == {"nas", "msi-laptop"}
    for row in blob["targets"]:
        assert row["ok"] is False
        assert row["live"] is False
        assert "unset" in row["detail"].lower() or "unread" in row["detail"].lower()
        assert row["source"]
    assert blob["pending"] == []
    assert blob["crew_configured"] is False


def test_create_pending_offline_and_list(client: TestClient, store: Path) -> None:
    r = _create(client)
    assert r.status_code == 200, r.text
    row = r.json()["action"]
    assert row["state"] == "pending_approval"
    assert row["target_id"] == "nas"
    assert row["action"] == "status"
    assert row["requested_by"] == "jian"
    assert row["crew_status"] == "offline"
    pending = client.get("/v1/devices/actions?state=pending_approval", headers=_auth()).json()
    assert pending["actions"][0]["id"] == row["id"]
    raw = store.read_text(encoding="utf-8")
    assert "pending_approval" in raw
    assert "sk-" not in raw


def test_create_links_crew_confirm_when_configured(
    client: TestClient, crew: FakeCrew
) -> None:
    r = _create(client, target="msi-laptop", extra={"parameters": {"one": "msi-1"}})
    assert r.status_code == 200, r.text
    row = r.json()["action"]
    assert row["crew_confirm_id"] == "cnf_test1"
    assert row["crew_confirm_url"] == "http://127.0.0.1:8020/crew/confirms/cnf_test1"
    assert row["crew_status"] == "linked"
    assert crew.calls[0][0] == "POST"
    assert crew.calls[0][1].endswith("/crew/confirms")
    assert crew.calls[0][2]["source"] == "netie-control"


def test_create_survives_crew_offline(client: TestClient, crew: FakeCrew) -> None:
    crew.offline = True
    r = _create(client)
    assert r.status_code == 200, r.text
    assert r.json()["action"]["state"] == "pending_approval"
    assert r.json()["action"]["crew_status"] == "unreachable"


# --- approve / reject / idempotency ----------------------------------------------------


def test_approve_reject_and_audit(client: TestClient, crew: FakeCrew) -> None:
    created = _create(client, extra={"parameters": {"box": "box-1"}})
    aid = created.json()["action"]["id"]
    ok = client.post(
        f"/v1/devices/actions/{aid}/approve",
        headers=_auth(),
        json={"reason": "looked at the card"},
    )
    assert ok.status_code == 200, ok.text
    row = ok.json()["action"]
    assert row["state"] == "completed"
    assert row["execution_done"] is True
    assert row["decided_by"] == "owner"
    confirm_posts = [c for c in crew.calls if c[0] == "POST" and "/crew/confirms/" in c[1]]
    assert confirm_posts
    assert confirm_posts[0][2]["approved"] is True
    other = _create(client, action="stop", extra={"parameters": {"box": "box-1"}})
    rid = other.json()["action"]["id"]
    no = client.post(
        f"/v1/devices/actions/{rid}/reject",
        headers=_auth(),
        json={"reason": "not now"},
    )
    assert no.json()["action"]["state"] == "rejected"
    audit = client.get("/v1/devices/audit", headers=_auth()).json()["audit"]
    events = {row["event"] for row in audit}
    assert "created" in events
    assert "approved" in events
    assert "executed" in events
    assert "rejected" in events


def test_double_approve_is_idempotent_no_second_crew_post(
    client: TestClient, crew: FakeCrew
) -> None:
    aid = _create(client).json()["action"]["id"]
    first = client.post(
        f"/v1/devices/actions/{aid}/approve",
        headers=_auth(),
        json={"reason": "once"},
    )
    n = len(crew.calls)
    second = client.post(
        f"/v1/devices/actions/{aid}/approve",
        headers=_auth(),
        json={"reason": "twice"},
    )
    assert second.status_code == 200
    assert second.json()["idempotent"] is True
    assert second.json()["action"]["id"] == first.json()["action"]["id"]
    assert len(crew.calls) == n
    audit = client.get("/v1/devices/audit", headers=_auth()).json()["audit"]
    assert any(row["event"] == "approve_idempotent" for row in audit)


def test_approve_after_reject_conflicts(client: TestClient) -> None:
    aid = _create(client).json()["action"]["id"]
    client.post(
        f"/v1/devices/actions/{aid}/reject",
        headers=_auth(),
        json={"reason": "no"},
    )
    r = client.post(
        f"/v1/devices/actions/{aid}/approve",
        headers=_auth(),
        json={"reason": "changed mind"},
    )
    assert r.status_code == 409


def test_approve_requires_reason(client: TestClient) -> None:
    aid = _create(client).json()["action"]["id"]
    r = client.post(f"/v1/devices/actions/{aid}/approve", headers=_auth(), json={})
    assert r.status_code == 422


# --- safety rails ----------------------------------------------------------------------


def test_refuses_openvault_port_restart(client: TestClient) -> None:
    r = _create(
        client,
        target="nas",
        action="restart",
        extra={"parameters": {"host": "http://127.0.0.1:5000"}},
    )
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "refused"
    assert ":5000" in detail["reason"]
    assert "openvault" in detail["reason"].lower()
    audit = client.get("/v1/devices/audit", headers=_auth()).json()["audit"]
    assert any(row["event"] == "blocked" for row in audit)


def test_refuses_live_crew_restart(client: TestClient) -> None:
    r = _create(
        client,
        action="restart",
        extra={"parameters": {"url": "http://127.0.0.1:8020/crew"}},
    )
    assert r.status_code == 403
    assert ":8020" in r.json()["detail"]["reason"]
    audit = client.get("/v1/devices/audit", headers=_auth()).json()["audit"]
    assert any("8020" in str(row.get("reason") or "") for row in audit)


def test_refuses_protected_target_ids(client: TestClient) -> None:
    for tid in ("openvault", "netie-openvault", "crew", "netie-crew"):
        r = _create(client, extra={"target_id": tid, "action": "restart"})
        assert r.status_code == 403, tid


def test_refuses_raw_shell(client: TestClient) -> None:
    r = _create(client, action="shell", extra={"parameters": {"bin": "ls"}})
    assert r.status_code == 403
    assert "shell" in r.json()["detail"]["reason"].lower()
    r2 = client.post(
        "/v1/devices/actions",
        headers=_auth(),
        json={
            "target_id": "nas",
            "action": "status",
            "rationale": "no",
            "requested_by": "jian",
            "parameters": {"cmd": "reboot"},
        },
    )
    assert r2.status_code == 422


def test_refuses_credential_fields_and_does_not_echo_them(client: TestClient) -> None:
    r = client.post(
        "/v1/devices/actions",
        headers=_auth(),
        json={
            "target_id": "nas",
            "action": "status",
            "rationale": "no",
            "requested_by": "jian",
            "parameters": {"password": "hunter2"},
        },
    )
    assert r.status_code == 422
    assert "hunter2" not in r.text
    assert "password" in r.json()["detail"].lower() or "credential" in r.json()["detail"].lower()


def test_unit_safety_refusal_ports_and_shell() -> None:
    assert devices.safety_refusal("nas", "status", {}) is None
    why5000 = devices.safety_refusal("nas", "restart", {"url": "http://127.0.0.1:5000"})
    assert why5000 and ":5000" in why5000
    why8020 = devices.safety_refusal("msi-laptop", "reboot", {"host": "127.0.0.1:8020"})
    assert why8020 and ":8020" in why8020
    assert devices.safety_refusal("nas", "exec", {})
    assert devices.safety_refusal("openvault", "stop", {})


# --- redaction / plane 4 / isolation ---------------------------------------------------


def test_redact_does_not_keep_bearer_or_sk(client: TestClient, store: Path) -> None:
    r = _create(
        client,
        extra={"rationale": "Bearer ghp_notarealtoken12345678 and sk-demo12345678"},
    )
    assert r.status_code == 200, r.text
    body = r.text
    assert "ghp_notarealtoken12345678" not in body
    assert "sk-demo12345678" not in body
    raw = store.read_text(encoding="utf-8")
    assert "ghp_notarealtoken12345678" not in raw
    assert ADMIN not in raw


def test_devices_page_and_nav_do_not_touch_desk_forms(client: TestClient) -> None:
    page = client.get("/devices")
    assert page.status_code == 200
    assert "NAS / MSI PC" in page.text
    assert "Pending approval" in page.text
    desk = client.get("/").text
    assert 'href="/devices">NAS / MSI PC</a>' in desk
    assert 'href="/admin">Admin CRM</a>' in desk
    assert 'href="/chat">Agent chat</a>' in desk
    assert "<form" not in desk.lower()
    assert "<iframe" not in desk.lower()
    assert client.post("/v1/run").status_code == 405
    assert client.post("/v1/goal").status_code == 405
    assert client.post("/v1/route").status_code == 405
    assert client.post("/v1/secrets").status_code == 405


def test_devices_module_does_not_import_crm_feed_or_chat() -> None:
    import netie_control.devices as mod
    import netie_control.devices_routes as routes

    assert "netie_control.crm" not in mod.__dict__
    assert "netie_control.agent_feed" not in mod.__dict__
    assert "netie_control.agent_chat" not in mod.__dict__
    assert "netie_control.crm" not in routes.__dict__
    assert "netie_control.agent_feed" not in routes.__dict__
    assert "netie_control.agent_chat" not in routes.__dict__


def test_devices_get_is_no_store(client: TestClient) -> None:
    r = client.get("/devices")
    assert r.headers.get("cache-control") == "no-store"
    r2 = client.get("/v1/devices", headers=_auth())
    assert r2.headers.get("cache-control") == "no-store"


def test_feed_write_still_names_wave_c1(client: TestClient) -> None:
    r = client.post("/api/agent-feed", json={"approve": True})
    assert r.status_code == 405
    assert r.json()["owner"] == "Wave C1"
