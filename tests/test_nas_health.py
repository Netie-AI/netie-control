"""Wave C2 unit tests: NAS health aggregation, SSRF, read-only probes."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from netie_control import nas_health


def test_default_targets_cover_nas_wiki_library_console_vault_crew() -> None:
    ids = [t.id for t in nas_health.default_targets()]
    assert ids == [
        "nas-hub",
        "bookstack",
        "library",
        "owner-console",
        "openvault",
        "crew",
    ]
    ports = {t.port for t in nas_health.default_targets()}
    assert ports == {8800, 8310, 8311, 8320, 5000, 8020}
    vault = next(t for t in nas_health.default_targets() if t.id == "openvault")
    crew = next(t for t in nas_health.default_targets() if t.id == "crew")
    assert vault.path == "/health"
    assert crew.path == "/health"
    assert vault.port in nas_health.IMMUTABLE_PORTS
    assert crew.port in nas_health.IMMUTABLE_PORTS


def test_ssrf_refuses_off_list_hosts_ports_schemes_and_userinfo() -> None:
    assert nas_health.refuse_url("https://example.com/") is not None
    assert nas_health.refuse_url("http://127.0.0.1:22/") is not None
    assert nas_health.refuse_url("http://127.0.0.1:80/") is not None
    assert nas_health.refuse_url("http://169.254.169.254:8800/") is not None
    assert nas_health.refuse_url("file:///etc/passwd") is not None
    assert nas_health.refuse_url("gopher://127.0.0.1:8800/") is not None
    assert nas_health.refuse_url("http://user:secret@127.0.0.1:8800/") is not None
    assert nas_health.refuse_url("http://127.0.0.1:8800/") is None
    assert nas_health.refuse_url("http://127.0.0.1:5000/health") is None
    assert nas_health.refuse_url("http://127.0.0.1:8020/health") is None


def test_ssrf_does_not_open_a_socket_for_off_list(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []

    class Boom:
        def __init__(self, *a: object, **k: object) -> None:
            opened.append("open")
            raise AssertionError("socket must not open")

    monkeypatch.setattr(nas_health.http.client, "HTTPConnection", Boom)
    monkeypatch.setattr(nas_health.http.client, "HTTPSConnection", Boom)
    row = nas_health.http_get("https://example.com/health")
    assert row["state"] == "down"
    assert "allowlisted" in row["detail"].lower() or "not an open proxy" in row["detail"].lower()
    assert opened == []
    assert row["http_status"] is None
    assert row["mutated"] is False
    row2 = nas_health.http_get("http://10.0.0.5:8800/")
    assert row2["ok"] is False
    assert opened == []


def test_classify_and_aggregate() -> None:
    assert nas_health.classify(200, 12, True) == "healthy"
    assert nas_health.classify(200, 2000, True) == "degraded"
    assert nas_health.classify(404, 10, True) == "degraded"
    assert nas_health.classify(500, 10, True) == "down"
    assert nas_health.classify(302, 10, True) == "down"
    assert nas_health.classify(None, 0, False) == "down"
    assert nas_health.aggregate_state(["healthy", "healthy"]) == "healthy"
    assert nas_health.aggregate_state(["healthy", "down"]) == "degraded"
    assert nas_health.aggregate_state(["down", "down"]) == "down"
    assert nas_health.aggregate_state(["healthy", "degraded"]) == "degraded"


def test_collect_aggregates_mocked_targets() -> None:
    def fake(url: str, timeout: float = 1.5) -> dict:
        if ":8800" in url:
            return {
                "ok": True,
                "http_status": 200,
                "latency_ms": 8,
                "state": "healthy",
                "detail": "HTTP 200",
                "mutated": False,
            }
        if ":5000" in url:
            return {
                "ok": False,
                "http_status": 500,
                "latency_ms": 3,
                "state": "down",
                "detail": "HTTP 500",
                "mutated": False,
            }
        return {
            "ok": True,
            "http_status": 200,
            "latency_ms": 20,
            "state": "healthy",
            "detail": "HTTP 200",
            "mutated": False,
        }

    blob = nas_health.collect(get=fake)
    assert blob["read_only"] is True
    assert blob["mutates"] is False
    assert blob["restart"] is False
    assert blob["aggregate"] == "degraded"
    rows = {r["id"]: r for r in blob["targets"]}
    assert rows["nas-hub"]["state"] == "healthy"
    assert rows["openvault"]["state"] == "down"
    assert rows["openvault"]["immutable"] is True
    assert rows["crew"]["immutable"] is True
    assert all(r["method"] == "GET" for r in blob["targets"])
    assert all(r["mutated"] is False for r in blob["targets"])


def test_collect_all_down_is_down() -> None:
    def fake(url: str, timeout: float = 1.5) -> dict:
        return {
            "ok": False,
            "http_status": None,
            "latency_ms": 0,
            "state": "down",
            "detail": "unreachable",
            "mutated": False,
        }

    blob = nas_health.collect(get=fake)
    assert blob["aggregate"] == "down"


def test_unknown_target_id_is_not_a_proxy() -> None:
    blob = nas_health.collect(target_id="http://example.com")
    assert blob["ok"] is False
    assert blob["targets"] == []
    blob2 = nas_health.collect(target_id="not-a-tile")
    assert blob2["ok"] is False


def test_redirect_is_unread_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    stolen = {"hit": False}

    class Gateway(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{stolen_port}/stolen")
            self.end_headers()

        def log_message(self, fmt: str, *args: object) -> None:
            return

    class Stolen(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            stolen["hit"] = True
            body = json.dumps({"status": "ok"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    stolen_http = ThreadingHTTPServer(("127.0.0.1", 0), Stolen)
    stolen_port = stolen_http.server_address[1]
    gate_http = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    gate_port = gate_http.server_address[1]
    threading.Thread(target=stolen_http.serve_forever, daemon=True).start()
    threading.Thread(target=gate_http.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(
            nas_health,
            "ALLOWED_PORTS",
            frozenset({gate_port, stolen_port, *nas_health.ALLOWED_PORTS}),
        )
        row = nas_health.http_get(f"http://127.0.0.1:{gate_port}/health")
        assert stolen["hit"] is False
        assert row["state"] == "down"
        assert "redirect" in row["detail"].lower()
        assert row["http_status"] == 302
        assert row["method"] == "GET"
    finally:
        gate_http.shutdown()
        stolen_http.shutdown()


def test_source_is_get_only_and_has_no_restart_call() -> None:
    text = Path(nas_health.__file__).read_text(encoding="utf-8")
    assert 'conn.request("GET"' in text
    assert 'conn.request("POST"' not in text
    assert 'conn.request("PUT"' not in text
    assert 'conn.request("PATCH"' not in text
    assert 'conn.request("DELETE"' not in text
    assert "def restart" not in text
    assert "systemd" not in text.lower()
    assert "docker restart" not in text.lower()
