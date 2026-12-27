"""Wave C2 unit tests: routing policies, spend caps, RUMA, no vault material."""

from __future__ import annotations

import logging

import pytest

from netie_control import llm_policy


@pytest.fixture(autouse=True)
def _reset() -> None:
    llm_policy.reset_store()
    yield
    llm_policy.reset_store()


def test_defaults_are_claude_first_except_guest_trial() -> None:
    blob = llm_policy.list_policies()
    rows = {p["app"]: p for p in blob["policies"]}
    assert set(rows) == {"dms", "crew", "crew-preview", "guest-trial"}
    for app in ("dms", "crew", "crew-preview"):
        assert rows[app]["primary"] == "claude"
        assert rows[app]["fallback"] == "gemini"
        assert rows[app]["ruma_allowed"] is False
        assert rows[app]["chooses_route"] is False
    guest = rows["guest-trial"]
    assert guest["primary"] == "gemini"
    assert guest["fallback"] == "none"
    assert guest["daily_spend_cap_usd"] == llm_policy.GUEST_DAILY_MAX_USD
    assert guest["session_spend_cap_usd"] == llm_policy.GUEST_SESSION_MAX_USD
    assert blob["chooses_route"] is False
    assert blob["ruma_allowed"] is False


def test_guest_trial_cannot_raise_caps_or_route_claude() -> None:
    with pytest.raises(llm_policy.PolicyError) as cap_err:
        llm_policy.put_policy("guest-trial", {"daily_spend_cap_usd": 50})
    assert cap_err.value.code == "spend_cap_invalid"
    with pytest.raises(llm_policy.PolicyError) as paid:
        llm_policy.put_policy("guest-trial", {"primary": "claude"})
    assert paid.value.status == 403
    assert paid.value.code == "guest_trial_paid_route"
    with pytest.raises(llm_policy.PolicyError) as fb:
        llm_policy.put_policy("guest-trial", {"fallback": "claude"})
    assert fb.value.code == "guest_trial_paid_route"


def test_guest_trial_session_cap_is_required_and_bounded() -> None:
    ok = llm_policy.put_policy(
        "guest-trial",
        {"daily_spend_cap_usd": 0.5, "session_spend_cap_usd": 0.1},
    )
    assert ok.daily_spend_cap_usd == 0.5
    assert ok.session_spend_cap_usd == 0.1
    with pytest.raises(llm_policy.PolicyError) as missing:
        llm_policy.put_policy("guest-trial", {"session_spend_cap_usd": None})
    assert missing.value.code == "spend_cap_invalid"
    with pytest.raises(llm_policy.PolicyError):
        llm_policy.put_policy("guest-trial", {"session_spend_cap_usd": 9})


def test_dms_can_change_fallback_and_cap_but_stays_claude_first() -> None:
    pol = llm_policy.put_policy(
        "dms", {"fallback": "none", "daily_spend_cap_usd": 12.5}
    )
    assert pol.primary == "claude"
    assert pol.fallback == "none"
    assert pol.daily_spend_cap_usd == 12.5
    with pytest.raises(llm_policy.PolicyError) as err:
        llm_policy.put_policy("dms", {"primary": "gemini"})
    assert err.value.code == "claude_first"


def test_ruma_in_any_field_raises_and_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="netie_control.llm_policy")
    with pytest.raises(llm_policy.RumaForbidden):
        llm_policy.put_policy("dms", {"fallback": "ruma"})
    with pytest.raises(llm_policy.RumaForbidden):
        llm_policy.assert_not_ruma({"profile": "RUMA-prod"}, where="unit")
    with pytest.raises(llm_policy.RumaForbidden):
        llm_policy.run_probe({"app": "dms", "provider": "ruma"})
    assert any("RUMA bind refused" in r.message for r in caplog.records)


def test_credential_shaped_fields_and_tokens_are_refused() -> None:
    with pytest.raises(llm_policy.PolicyError) as err:
        llm_policy.put_policy("dms", {"password": "x"})
    assert err.value.code == "secret_refused"
    with pytest.raises(llm_policy.PolicyError):
        llm_policy.run_probe({"app": "dms", "notes": "sk-live-abcdefghijklmnopqrstuvwxyz"})
    blob = llm_policy.list_policies()
    assert "sk-live" not in str(blob)


def test_spend_cap_blocks_probe_before_openvault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = {"n": 0}

    def boom(_payload: dict) -> dict:
        called["n"] += 1
        raise AssertionError("OpenVault must not be called when the cap is already spent")

    monkeypatch.setattr(llm_policy, "call_openvault_probe", boom)
    llm_policy.put_policy(
        "guest-trial",
        {"daily_spend_cap_usd": 0.02, "session_spend_cap_usd": 0.02},
    )
    llm_policy.record_spend("guest-trial", 0.02, "sess-1")
    with pytest.raises(llm_policy.CapExceeded) as daily:
        llm_policy.run_probe({"app": "guest-trial", "session_id": "sess-1"})
    assert daily.value.status == 429
    assert called["n"] == 0


def test_session_cap_is_separate_from_daily(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        llm_policy,
        "call_openvault_probe",
        lambda _p: {"provider": "gemini", "model": "flash", "latency_ms": 4, "status": "ok"},
    )
    llm_policy.put_policy(
        "guest-trial",
        {"daily_spend_cap_usd": 1.0, "session_spend_cap_usd": 0.02},
    )
    llm_policy.run_probe({"app": "guest-trial", "session_id": "a"})
    llm_policy.run_probe({"app": "guest-trial", "session_id": "a"})
    with pytest.raises(llm_policy.CapExceeded) as sess:
        llm_policy.run_probe({"app": "guest-trial", "session_id": "a"})
    assert "session" in sess.value.kind
    # A new session can still spend against the daily cap.
    third = llm_policy.run_probe({"app": "guest-trial", "session_id": "b"})
    assert third["provider"] == "gemini"


def test_probe_result_drops_secret_shaped_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        llm_policy,
        "call_openvault_probe",
        lambda _p: llm_policy.slim_probe_result(
            {
                "provider": "claude",
                "model": "sonnet",
                "latency_ms": 11,
                "status": "ok",
                "ledger": "drop-me",
                "holder": "someone",
            },
            latency_ms=11,
        ),
    )
    out = llm_policy.run_probe({"app": "dms"})
    assert out["provider"] == "claude"
    assert out["model"] == "sonnet"
    assert out["latency_ms"] == 11
    assert out["status"] == "ok"
    assert "ledger" not in out
    assert "holder" not in out
    assert "sk-" not in str(out)


def test_openvault_ruma_result_is_403(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        llm_policy,
        "call_openvault_probe",
        lambda _p: llm_policy.slim_probe_result(
            {"provider": "ruma", "model": "x", "status": "ok"}, latency_ms=1
        ),
    )
    with pytest.raises(llm_policy.RumaForbidden):
        llm_policy.run_probe({"app": "dms"})


def test_probe_origin_refuses_off_box_and_userinfo() -> None:
    assert llm_policy.probe_origin_ok("https://example.com/api/probe") is not None
    assert llm_policy.probe_origin_ok("http://user:pass@127.0.0.1:5000/api/probe") is not None
    assert llm_policy.probe_origin_ok("http://127.0.0.1:9/api/probe") is not None
    assert llm_policy.probe_origin_ok("http://127.0.0.1:5000/api/probe") is None


def test_unknown_app_is_404() -> None:
    with pytest.raises(llm_policy.PolicyError) as err:
        llm_policy.get_policy("airgpt")
    assert err.value.status == 404


def test_call_openvault_probe_uses_configured_base_and_drops_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen: dict[str, object] = {"path": "", "body": b"", "method": ""}

    class Vault(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            seen["method"] = "POST"
            seen["path"] = self.path
            seen["body"] = self.rfile.read(length)
            payload = {
                "provider": "claude",
                "model": "sonnet",
                "latency_ms": 6,
                "status": "ok",
                "token": "sk-should-not-return",
            }
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            self.send_response(500)
            self.end_headers()

        def log_message(self, fmt: str, *args: object) -> None:
            return

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Vault)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("OPENVAULT_BASE_URL", f"http://127.0.0.1:{port}")
        out = llm_policy.call_openvault_probe({"app": "dms", "primary": "claude"})
        assert seen["method"] == "POST"
        assert seen["path"] == "/api/probe"
        assert out["provider"] == "claude"
        assert out["model"] == "sonnet"
        assert "token" not in out
        assert "sk-" not in str(out)
        req = json.loads(seen["body"] or b"{}")
        assert "password" not in req
        assert req["app"] == "dms"
    finally:
        httpd.shutdown()


def test_source_never_posts_infer_and_never_spells_vault_material() -> None:
    from pathlib import Path

    text = Path(llm_policy.__file__).read_text(encoding="utf-8")
    assert llm_policy.PROBE_PATH == "/api/probe"
    assert 'PROBE_PATH = "/v1/infer"' not in text
    assert 'f"{base}/v1/infer"' not in text
    assert "conn.request(\"POST\"" in text
    assert "conn.request(\"POST\", path" in text
