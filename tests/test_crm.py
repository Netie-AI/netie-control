"""Wave B1 Admin CRM: persist, auth fail-closed, guest links, no keys."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from netie_control import crm, sources
from netie_control.app import create_app
from netie_control.sources import Reading
from tests.test_control_stays_plane_4 import _quiet_peer_probes  # noqa: F401

ADMIN = "test-admin-token-xx"


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "crm.json"
    monkeypatch.setenv(crm.ENV_CRM_PATH, str(path))
    monkeypatch.setenv(crm.ENV_ADMIN, ADMIN)
    return path


@pytest.fixture()
def client(store: Path) -> TestClient:
    return TestClient(create_app())


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN}"}


def test_admin_is_off_when_token_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(crm.ENV_ADMIN, raising=False)
    monkeypatch.setenv(crm.ENV_CRM_PATH, str(tmp_path / "crm.json"))
    client = TestClient(create_app())
    page = client.get("/admin")
    assert page.status_code == 401
    assert "Admin CRM is off" in page.text
    assert client.get("/v1/crm/accounts").status_code == 401
    assert client.post("/v1/crm/accounts", json={"name": "x"}).status_code == 401
    assert client.get("/").status_code == 200
    assert client.post("/v1/run").status_code == 405
    assert client.post("/v1/secrets").status_code == 405


def test_crm_routes_need_bearer(client: TestClient) -> None:
    assert client.get("/v1/crm/accounts").status_code == 401
    assert client.get("/v1/crm/invites").status_code == 401
    assert client.get("/v1/llm-routing").status_code == 401
    bad = client.get("/v1/crm/accounts", headers={"Authorization": "Bearer not-the-admin-token"})
    assert bad.status_code == 401
    assert ADMIN not in bad.text
    assert "not-the-admin-token" not in bad.text


def test_account_create_patch_and_audit(client: TestClient, store: Path) -> None:
    created = client.post(
        "/v1/crm/accounts",
        headers=_auth(),
        json={
            "name": "Northwind",
            "kind": "customer",
            "role": "member",
            "status": "active",
            "apps": ["airgpt", "dms"],
            "email": "ops@example.com",
        },
    )
    assert created.status_code == 200, created.text
    account = created.json()["account"]
    assert account["name"] == "Northwind"
    assert account["created_at"]
    assert account["updated_at"]
    assert account["created_by"] == "admin"
    assert "airgpt" in account["apps"]
    listed = client.get("/v1/crm/accounts", headers=_auth()).json()["accounts"]
    assert len(listed) == 1
    patched = client.patch(
        f"/v1/crm/accounts/{account['id']}",
        headers=_auth(),
        json={"status": "suspended", "role": "investor"},
    )
    assert patched.status_code == 200
    assert patched.json()["account"]["status"] == "suspended"
    assert patched.json()["account"]["role"] == "investor"
    assert patched.json()["account"]["updated_at"] >= account["updated_at"]
    raw = store.read_text(encoding="utf-8")
    assert "Northwind" in raw
    assert "sk-" not in raw


def test_guest_trial_links_for_dms_and_crew(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NETIE_DMS_URL", "http://127.0.0.1:8091")
    minted = client.post(
        "/v1/crm/invites",
        headers=_auth(),
        json={"kind": "guest_trial", "apps": ["dms", "crew"]},
    )
    assert minted.status_code == 200, minted.text
    invite = minted.json()["invite"]
    assert invite["kind"] == "guest_trial"
    assert set(invite["apps"]) == {"dms", "crew"}
    token = invite["token"]
    hrefs = {row["app"]: row for row in invite["destinations"]}
    assert hrefs["dms"]["ok"] is True
    assert hrefs["dms"]["href"].startswith("http://127.0.0.1:8091/guest-trial")
    assert hrefs["dms"]["carries_admin"] is False
    assert hrefs["dms"]["carries_ruma"] is False
    assert hrefs["crew"]["ok"] is True
    public = client.get(f"/v1/invite/{token}")
    assert public.status_code == 200
    body = public.json()
    assert body["carries_admin"] is False
    assert body["carries_ruma"] is False
    assert body["vault_owner"] == "OpenVault"
    # Public lookup is one invite, never the account book.
    assert "accounts" not in body
    assert client.get("/v1/invite/no-such-token").status_code == 404


def test_guest_trial_rejects_non_dms_crew(client: TestClient) -> None:
    r = client.post(
        "/v1/crm/invites",
        headers=_auth(),
        json={"kind": "guest_trial", "apps": ["airgpt"]},
    )
    assert r.status_code == 400


def test_revoke_withholds_destination(client: TestClient) -> None:
    minted = client.post(
        "/v1/crm/invites",
        headers=_auth(),
        json={"kind": "guest_trial", "apps": ["crew"]},
    )
    invite = minted.json()["invite"]
    revoked = client.post(
        f"/v1/crm/invites/{invite['id']}/revoke",
        headers=_auth(),
        json={},
    )
    assert revoked.json()["invite"]["status"] == "revoked"
    lookup = client.get(f"/v1/invite/{invite['token']}").json()
    assert lookup["status"] == "revoked"
    assert lookup["destinations"][0]["href"] is None


def test_refuses_credential_fields(client: TestClient) -> None:
    r = client.post(
        "/v1/crm/accounts",
        headers=_auth(),
        json={"name": "evil", "password": "nope"},
    )
    assert r.status_code == 400
    assert "405" in r.json()["detail"]
    r2 = client.post(
        "/v1/crm/accounts",
        headers=_auth(),
        json={"name": "evil", "vault_admin": "nope"},
    )
    assert r2.status_code == 400


def test_admin_page_is_not_airgpt_and_desk_stays_form_free(client: TestClient) -> None:
    page = client.get("/admin")
    assert page.status_code == 200
    assert "AirGPT" in page.text
    assert "not admin CRM" in page.text
    assert "Admin CRM" in page.text
    assert page.headers.get("cache-control") == "no-store"
    desk = client.get("/").text
    assert 'href="/admin">Admin CRM</a>' in desk
    assert "<form" not in desk.lower()
    assert client.post("/v1/run").status_code == 405
    assert client.post("/v1/route").status_code == 405
    assert client.post("/v1/goal").status_code == 405
    assert client.post("/v1/secrets").status_code == 405


def test_wave_b2_agent_feed_is_not_this_change() -> None:
    pkg = Path(__file__).resolve().parents[1] / "netie_control"
    assert not (pkg / "agent_feed.py").exists()


def test_dms_host_unset_is_named_absence_not_invented(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NETIE_DMS_URL", raising=False)
    minted = client.post(
        "/v1/crm/invites",
        headers=_auth(),
        json={"kind": "guest_trial", "apps": ["dms"]},
    )
    dest = minted.json()["invite"]["destinations"][0]
    assert dest["ok"] is False
    assert dest["href"] is None
    assert "invent" in dest["detail"].lower() or "unread" in dest["detail"].lower()


def test_index_does_not_wait_on_crm_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(crm.ENV_CRM_PATH, str(tmp_path / "missing-dir" / "crm.json"))
    monkeypatch.delenv(crm.ENV_ADMIN, raising=False)
    monkeypatch.setattr(
        sources,
        "openvault_view",
        lambda: Reading.unreachable("http://127.0.0.1:5000/api/healthz", "test: no vault"),
    )
    page = TestClient(create_app()).get("/")
    assert page.status_code == 200
    assert "Holds no keys" in page.text
