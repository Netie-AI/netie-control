"""Wave B2: live agent feed. Display only. Allowlist. Redact. Degrade. SSE."""

from __future__ import annotations

import http.server
import json
import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient

from netie_control import access_guard, agent_feed, imprint
from netie_control.app import FORBIDDEN, create_app
from netie_control.sources import Reading
from tests.test_access_guard import AUD, KID, SIGNER, TEAM, _hdr, _jwks, _token
from tests.test_control_stays_plane_4 import _quiet_peer_probes  # noqa: F401

CREW = "http://127.0.0.1:8020"


def _ev(**kw: Any) -> dict[str, Any]:
    base = {
        "timestamp": "2026-12-27T04:00:00Z",
        "source": "crew",
        "agent_or_space": "Scout",
        "action": "run",
        "status": "running",
        "summary": "fetch hud",
        "needs_approval": False,
        "link": "",
    }
    base.update(kw)
    return base


def _ok(data: Any, source: str = CREW + "/crew/belt") -> Reading:
    return Reading(ok=True, data=data, source=source)


def _unread(url: str, why: str = "timeout") -> Reading:
    return Reading.unreachable(url, why)


@pytest.fixture()
def client() -> TestClient:
    return TestClient(create_app())


def test_normalize_crew_belt_and_confirms() -> None:
    events = agent_feed.normalize_crew_belt(
        {
            "wakes": [{"kind": "timer", "state": "pending", "note": "morning brief"}],
            "assignments": [{"agent": "Scout", "title": "fetch hud", "spec": "Cortex#164"}],
            "confirms": [{"id": "c1", "note": "deploy?"}],
            "handoffs": [{"ticket": "dms#1", "from": "Scout", "note": "pass"}],
            "tickets": {"items": [{"repo": "Netie-AI/Cortex", "number": 4, "title": "chore"}]},
        }
    )
    actions = {ev["action"] for ev in events}
    assert actions >= {"wake", "assign", "confirm", "handoff", "ticket"}
    confirms = [ev for ev in events if ev["action"] == "confirm"]
    assert confirms and confirms[0]["needs_approval"] is True
    assign = next(ev for ev in events if ev["action"] == "assign")
    assert assign["agent_or_space"] == "Scout"


def test_normalize_activity_jobs_runs_and_dms() -> None:
    act = agent_feed.normalize_crew_activity(
        {"events": [{"agent": "Pad-1", "action": "think", "status": "running", "summary": "plan"}]}
    )
    assert act[0]["source"] == "crew"
    assert act[0]["agent_or_space"] == "Pad-1"
    jobs = agent_feed.normalize_crew_jobs({"jobs": [{"id": "j1", "status": "queued", "title": "scan"}]})
    assert jobs[0]["action"] == "job"
    runs = agent_feed.normalize_crew_runs({"runs": [{"id": "r1", "status": "ok", "title": "done"}]})
    assert runs[0]["action"] == "run"
    dms = agent_feed.normalize_dms(
        {"queries": [{"id": "q1", "status": "running", "summary": "count rows", "kind": "query"}]}
    )
    assert dms[0]["source"] == "dms"
    assert dms[0]["action"] == "query"


def test_redaction_strips_tokens_and_secret_keys() -> None:
    payload = {
        "token": "ghp_LIVESECRETVALUE",
        "note": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.aaaaaaaabbbbbbbb.ccccccccdddddddd",
        "nested": {"authorization": "secret-value", "title": "ok"},
        "access_token": "aaaa",
    }
    out = agent_feed.redact_payload(payload)
    blob = json.dumps(out)
    assert "ghp_LIVESECRETVALUE" not in blob
    assert "secret-value" not in blob
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in blob
    assert out["token"] == agent_feed.REDACTED
    assert out["nested"]["authorization"] == agent_feed.REDACTED
    assert out["nested"]["title"] == "ok"
    events = agent_feed.normalize_crew_activity(
        {
            "events": [
                {
                    "summary": "token=ghp_ABCDEFGHIJKLMNOP",
                    "agent": "Scout",
                    "action": "run",
                }
            ]
        }
    )
    assert "ghp_ABCDEFGHIJKLMNOP" not in events[0]["summary"]
    assert agent_feed.REDACTED in events[0]["summary"]


def test_ssrf_allowlist_refuses_off_box_and_userinfo(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def boom(req: Any, timeout: float | None = None) -> None:
        seen.append(getattr(req, "full_url", str(req)))
        raise AssertionError("must not open a socket")

    monkeypatch.setattr(agent_feed._OPENER, "open", boom)
    off = agent_feed.allowlisted_get_json("http://example.com/crew/activity")
    assert off.ok is False
    assert "allowlisted" in off.detail.lower() or "loopback" in off.detail.lower()
    assert seen == []
    other_port = agent_feed.probe_refusal("http://10.0.0.5:8020/crew/activity")
    assert other_port is not None
    cred = agent_feed.probe_refusal("http://user:s3cret@127.0.0.1:8020/crew/activity")
    assert cred is not None
    assert "s3cret" not in (cred.detail or "")
    assert "s3cret" not in (cred.source or "")
    assert "userinfo" in cred.detail.lower()
    star = agent_feed.probe_refusal("http://*.internal/crew/activity")
    assert star is not None
    monkeypatch.setenv("NETIE_CREW_URL", "http://*.evil.example")
    assert agent_feed.probe_refusal("http://star.evil.example/crew/activity") is not None
    monkeypatch.setenv("NETIE_CREW_URL", "http://10.0.0.0/8")
    assert agent_feed.probe_refusal("http://10.0.0.5/crew/activity") is not None


def test_configured_crew_origin_is_allowed_exact_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NETIE_CREW_URL", "http://crew-api:8020")
    assert agent_feed.probe_refusal("http://crew-api:8020/crew/activity") is None
    assert agent_feed.probe_refusal("http://crew-api:8021/crew/activity") is not None
    assert agent_feed.probe_refusal("https://crew-api:8020/crew/activity") is not None
    assert agent_feed.probe_refusal("http://crew-api.evil:8020/crew/activity") is not None
    monkeypatch.setenv("NETIE_DMS_URL", "http://dms-api:8088")
    assert agent_feed.probe_refusal("http://dms-api:8088/api/runs") is None
    assert agent_feed.probe_refusal("http://dms-api:8088/admin") is None  # origin allow, path is ours
    kb = agent_feed.probe_refusal("http://kb-api:8030/healthz")
    assert kb is not None


def test_query_cannot_pick_probe_host(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def rec(url: str, timeout: float = 1.5) -> Reading:
        seen.append(url)
        return _unread(url, "stub")

    monkeypatch.setenv("NETIE_CREW_URL", CREW)
    monkeypatch.delenv("NETIE_DMS_URL", raising=False)
    agent_feed.collect_feed(get_json=rec)
    assert seen
    assert all(u.startswith(CREW + "/crew/") for u in seen)
    assert not any("example.com" in u for u in seen)
    client = TestClient(create_app())
    monkeypatch.setattr(agent_feed, "collect_feed", lambda **k: {"ok": True, "events": [], "sources": []})
    r = client.get("/api/agent-feed", params={"url": "http://example.com/steal", "host": "evil"})
    assert r.status_code == 200
    assert "example.com" not in json.dumps(r.json())


def test_redirect_off_allowlist_is_not_followed() -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", "http://example.com/steal")
            self.end_headers()

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        reading = agent_feed.allowlisted_get_json(f"http://127.0.0.1:{port}/crew/activity")
        assert reading.ok is False
        assert reading.data is None
        why = (reading.detail or "").lower()
        assert "redirect" in why or "unreachable" in why
        assert "example.com" not in (reading.source or "")
    finally:
        httpd.shutdown()


def test_offline_upstream_returns_partial_feed_and_unread_badge() -> None:
    def fake(url: str, timeout: float = 1.5) -> Reading:
        if url.endswith("/crew/belt"):
            return _ok(
                {"wakes": [{"kind": "timer", "state": "idle", "note": "tick"}]},
                url,
            )
        return _unread(url, "timeout")

    blob = agent_feed.collect_feed(get_json=fake)
    assert blob["display_only"] is True
    assert blob["ok"] is True
    assert blob["events"]
    states = {row["id"]: row for row in blob["sources"]}
    assert states["crew.belt"]["state"] == "ok"
    assert states["crew.activity"]["state"] == "unread"
    assert states["crew.jobs"]["state"] == "unread"
    assert states["dms.runs"]["state"] == "unconfigured"
    assert states["crew.activity"]["ok"] is False
    assert "timeout" in (states["crew.activity"]["detail"] or "")
    assert blob["pending_approvals"] == 0


def test_all_unread_is_named_absence_not_green() -> None:
    blob = agent_feed.collect_feed(get_json=lambda url, timeout=1.5: _unread(url, "down"))
    assert blob["ok"] is False
    assert blob["events"] == []
    assert blob["detail"]
    assert all(row["state"] != "ok" for row in blob["sources"])
    assert any(row["state"] == "unread" for row in blob["sources"])


def test_filter_does_not_change_probes() -> None:
    blob = {
        "ok": True,
        "events": [
            _ev(source="crew", status="running"),
            _ev(source="dms", status="ok", action="query"),
            _ev(source="crew", status="pending", needs_approval=True),
        ],
        "sources": [],
        "pending_approvals": 1,
        "count": 3,
    }
    crew = agent_feed.filter_feed(blob, source="crew")
    assert crew["count"] == 2
    assert all(ev["source"] == "crew" for ev in crew["events"])
    pending = agent_feed.filter_feed(blob, status="pending")
    assert pending["count"] == 1
    assert pending["pending_approvals"] == 1


def test_http_snapshot_is_display_only(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        agent_feed,
        "collect_feed",
        lambda **k: {
            "ok": True,
            "display_only": True,
            "pending_approvals": 2,
            "events": [_ev(needs_approval=True, summary="wait")],
            "sources": [{"id": "crew.belt", "ok": True, "state": "ok", "detail": "", "source": CREW}],
            "count": 1,
            "rule": "display",
        },
    )
    r = client.get("/api/agent-feed")
    assert r.status_code == 200
    body = r.json()
    assert body["display_only"] is True
    assert body["pending_approvals"] == 2
    assert r.headers.get("cache-control") == "no-store"
    assert client.post("/api/agent-feed", json={"approve": True}).status_code == 405
    assert client.post("/api/agent-feed/stream", json={"approve": True}).status_code == 405
    refused = client.post("/api/agent-feed", json={"approve": True}).json()
    assert refused["owner"] == "Wave C1"
    assert client.post("/v1/run").status_code == 405
    assert set(FORBIDDEN) == {"/v1/secrets", "/v1/route", "/v1/goal", "/v1/run"}


def test_sse_stream_emits_one_feed_event(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    snap = {
        "ok": True,
        "display_only": True,
        "pending_approvals": 0,
        "events": [_ev()],
        "sources": [{"id": "crew.belt", "ok": True, "state": "ok", "detail": "", "source": CREW}],
        "count": 1,
    }
    monkeypatch.setattr(agent_feed, "collect_feed", lambda **k: snap)
    with client.stream("GET", "/api/agent-feed/stream?once=true") as r:
        assert r.status_code == 200
        assert "text/event-stream" in r.headers.get("content-type", "")
        assert r.headers.get("cache-control") == "no-store"
        raw = b"".join(r.iter_bytes())
    text = raw.decode("utf-8")
    assert "event: feed" in text
    assert "data: " in text
    line = next(ln for ln in text.splitlines() if ln.startswith("data: "))
    payload = json.loads(line[len("data: ") :])
    assert payload["display_only"] is True
    assert payload["events"][0]["agent_or_space"] == "Scout"


def test_page_has_live_feed_panel_sse_and_no_approve(client: TestClient) -> None:
    page = client.get("/").text
    assert "Live Agent Activity" in page
    assert 'id="feed"' in page
    assert "GET /api/agent-feed" in page
    assert "EventSource" in page
    assert "tickFeed" in page
    assert "does not approve" in page
    assert "Wave C1" in page
    assert "pending approvals" in page
    assert ">Approve<" not in page
    assert "id=\"feedApprove\"" not in page
    assert "<form" not in page.lower()
    assert "<iframe" not in page.lower()
    assert "Live feed not yet" in page
    assert 'id="stripFeed">unread</b>' in page
    assert "crm.py" not in page
    assert "llm_routing" not in page


def test_feed_guarded_when_access_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(access_guard.ENV_TEAM, TEAM)
    monkeypatch.setenv(access_guard.ENV_AUD, AUD)
    monkeypatch.setattr(access_guard, "_urllib_fetch", lambda url: _jwks((KID, SIGNER)))
    monkeypatch.setattr(imprint, "read", lambda: {"commit": "test", "source": "test"})
    on = TestClient(create_app())
    denied = on.get("/api/agent-feed")
    assert denied.status_code == 403
    assert "Cf-Access-Jwt-Assertion" in denied.text
    allowed = on.get("/api/agent-feed", headers=_hdr(_token()))
    assert allowed.status_code == 200
    stream = on.get("/api/agent-feed/stream?once=true", headers=_hdr(_token()))
    assert stream.status_code == 200


def test_dms_path_override_cannot_become_a_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NETIE_DMS_ACTIVITY_PATH", raising=False)
    assert agent_feed.dms_activity_path() == "/api/runs"
    monkeypatch.setenv("NETIE_DMS_ACTIVITY_PATH", "http://evil.example/x")
    assert agent_feed.dms_activity_path() == "/api/runs"
    monkeypatch.setenv("NETIE_DMS_ACTIVITY_PATH", "/ok/path")
    assert agent_feed.dms_activity_path() == "/ok/path"
    monkeypatch.setenv("NETIE_DMS_ACTIVITY_PATH", "../etc/passwd")
    assert agent_feed.dms_activity_path() == "/api/runs"
    monkeypatch.setenv("NETIE_DMS_ACTIVITY_PATH", "/api/runs?host=evil")
    assert agent_feed.dms_activity_path() == "/api/runs"


def test_safe_link_drops_javascript_and_off_box() -> None:
    assert agent_feed._safe_link("javascript:alert(1)") == ""
    assert agent_feed._safe_link("http://example.com/x") == ""
    assert agent_feed._safe_link("https://github.com/Netie-AI/netie-control")
    assert agent_feed._safe_link("http://127.0.0.1:8020/crew")
    assert agent_feed._safe_link("http://user:x@github.com/x") == ""
