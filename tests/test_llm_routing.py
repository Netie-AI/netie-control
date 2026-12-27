"""Wave B1 shared LLM routing: display only, fail unread, no credentials."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from netie_control import crm, llm_routing, sources
from netie_control.app import create_app
from netie_control.sources import Reading
from tests.test_control_stays_plane_4 import _quiet_peer_probes  # noqa: F401

ADMIN = "test-admin-token-xx"


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv(crm.ENV_ADMIN, ADMIN)
    monkeypatch.setenv(crm.ENV_CRM_PATH, str(tmp_path / "crm.json"))
    return TestClient(create_app())


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN}"}


def test_airgpt_is_a_user_tile_not_admin_crm() -> None:
    ids = [t["id"] for t in llm_routing.APP_TILES]
    assert ids == ["airgpt", "dms", "crew", "ad-studio", "owner-console"]
    air = next(t for t in llm_routing.APP_TILES if t["id"] == "airgpt")
    assert air["admin_crm"] is False
    assert air["kind"] == "user_app"
    assert "admin-crm" not in ids
    assert llm_routing.CUSTODY["ruma_allowed"] is False
    assert llm_routing.CUSTODY["openvault_admin_to_dms"] is False
    assert llm_routing.CUSTODY["openvault_admin_to_guest_apps"] is False
    assert llm_routing.CUSTODY["control_chooses_route"] is False
    assert llm_routing.CUSTODY["control_holds_credentials"] is False


def test_llm_routing_requires_admin(client: TestClient) -> None:
    assert client.get("/v1/llm-routing").status_code == 401
    assert client.post("/v1/llm-routing", json={"pick": "gemini"}).status_code != 200


def test_gateway_unread_is_named_not_green(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        sources,
        "loopback_get_json",
        lambda url, timeout=1.5: Reading.unreachable(url, "test: vault down"),
    )
    monkeypatch.setattr(
        sources,
        "loopback_get_status",
        lambda url, timeout=1.5: Reading.unreachable(url, "test: app down"),
    )
    body = client.get("/v1/llm-routing", headers=_auth()).json()
    assert body["display_only"] is True
    assert body["chooses_route"] is False
    assert body["gateway"]["ready"] is False
    assert body["gateway"]["unread"] is True
    assert body["gateway"]["health"]["live"] is False
    assert "test: vault down" in body["gateway"]["health"]["detail"]
    tiles = {t["id"]: t for t in body["tiles"]}
    assert tiles["airgpt"]["admin_crm"] is False
    assert tiles["airgpt"]["live"] is False
    assert tiles["airgpt"]["unread"] is True
    assert "invent" in tiles["airgpt"]["detail"].lower() or "unset" in tiles["airgpt"]["detail"].lower()
    assert tiles["crew"]["unread"] is True
    assert body["admin_crm"]["not_airgpt"] is True
    assert body["custody"]["ruma_allowed"] is False
    blob = str(body)
    assert "sk-" not in blob
    assert "ruma-" not in blob.lower()
    assert client.post("/v1/route").status_code == 405
    assert client.post("/v1/secrets").status_code == 405


def test_gateway_ready_does_not_claim_a_route_choice(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_json(url: str, timeout: float = 1.5) -> Reading:
        if url.endswith("/api/healthz"):
            return Reading(
                ok=True,
                data={"status": "ok", "service": "openvault", "ledger": "drop-me"},
                source=url,
            )
        if url.endswith("/api/providers/free"):
            return Reading(
                ok=True,
                data={"providers": [{"name": "gemini-shim"}, {"name": "claude-shim"}]},
                source=url,
            )
        return Reading.unreachable(url, "unexpected")

    monkeypatch.setattr(sources, "loopback_get_json", fake_json)
    monkeypatch.setattr(
        sources,
        "loopback_get_status",
        lambda url, timeout=1.5: Reading(ok=True, data={"up": True}, source=url),
    )
    monkeypatch.setenv("NETIE_AIRGPT_URL", "http://127.0.0.1:8099")
    body = client.get("/v1/llm-routing", headers=_auth()).json()
    assert body["gateway"]["ready"] is True
    assert body["gateway"]["chooses_route"] is False
    assert body["gateway"]["chain"] == llm_routing.GATEWAY_CHAIN
    assert "ledger" not in (body["gateway"]["health"]["data"] or {})
    assert "gemini-shim" in body["gateway"]["shims"]["names"]
    tiles = {t["id"]: t for t in body["tiles"]}
    assert tiles["airgpt"]["live"] is True
    assert tiles["airgpt"]["unread"] is False
    assert tiles["airgpt"]["routes_via"] == llm_routing.GATEWAY_CHAIN
    page = client.get("/admin").text
    assert "OpenVault -> Gemini shim / Claude API / Claude shim" in page or "OpenVault gateway" in page
    assert "RUMA" in page or "ruma" in page.lower() or "RUMA is refused" in page


def test_off_box_tile_url_is_refused_not_fetched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NETIE_DMS_URL", "https://example.com/dms")
    tile = next(t for t in llm_routing.APP_TILES if t["id"] == "dms")
    row = llm_routing._probe_tile(tile)
    assert row["live"] is False
    assert row["unread"] is True
    assert "loopback" in (row["detail"] or "").lower()


def test_contract_doc_exists_and_forbids_per_app_keys() -> None:
    doc = Path(__file__).resolve().parents[1] / "docs" / "SHARED_LLM_ROUTING.md"
    text = doc.read_text(encoding="utf-8")
    assert "OpenVault -> Gemini shim / Claude API / Claude shim" in text
    assert "NETIE_CONTROL_ADMIN_TOKEN" in text
    assert "RUMA" in text
    assert "AirGPT" in text
    assert "guest" in text.lower()
    assert "/v1/infer" in text
    assert "/v1/secrets" in text


def test_probes_do_not_send_admin_or_ruma_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custody: Control probes stay Accept-only. No admin credential on the wire."""
    monkeypatch.setenv("NETIE_AIRGPT_URL", "http://127.0.0.1:8099")
    monkeypatch.setenv(crm.ENV_ADMIN, ADMIN)

    def fake_json(url: str, timeout: float = 1.5) -> Reading:
        return Reading.unreachable(url, "test: no live vault")

    def fake_status(url: str, timeout: float = 1.5) -> Reading:
        return Reading.unreachable(url, "test: no live app")

    monkeypatch.setattr(sources, "loopback_get_json", fake_json)
    monkeypatch.setattr(sources, "loopback_get_status", fake_status)
    blob = llm_routing.routing_status()
    assert blob["custody"]["openvault_admin_to_dms"] is False
    assert blob["gateway"]["ready"] is False
    src = Path(__file__).resolve().parents[1] / "netie_control" / "llm_routing.py"
    text = src.read_text(encoding="utf-8")
    assert "Authorization" not in text
    assert "X-Netie-Admin" not in text
    assert "RUMA" not in text or "ruma_allowed" in text
