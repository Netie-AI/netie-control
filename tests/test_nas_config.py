"""Ticket 2.1: probes may reach configured hosts, and only those (founder Q4, 3 Dec).

On the NAS, Cortex, OpenVault and Crew are Docker DNS peers, not loopback. A host
outside loopback is probed only when it is the exact scheme, host and port of a
configured base URL env. No wildcard, no CIDR, no host from a request. Control stays
"not an open proxy". With every base URL env unset, the path is identical to main.
"""

from __future__ import annotations

import hashlib
import http.client
import http.server
import io
import json
import threading
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

from netie_control import imprint, sources
from netie_control.app import create_app
from netie_control.sources import Reading

BASE_ENVS = (
    "NETIE_CORTEX_URL",
    "NETIE_OPENVAULT_URL",
    "NETIE_CREW_URL",
    "NETIE_SIDECAR_URL",
)
OTHER_ENVS = ("NETIE_KB_URL", "NETIE_CONTROL_URL")


class _Wire:
    """Stands in for the network. Records every URL that would have left the box."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.urls: list[str] = []

    def opener_open(self, director: Any, req: Any, data: Any = None, timeout: Any = None) -> Any:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        self.urls.append(url)
        if self.fail:
            raise urllib.error.URLError("stub: peer down")
        path = urlparse(url).path
        body = json.dumps({"ok": True, "stub_path": path}).encode("utf-8")
        resp = io.BytesIO(body)
        resp.status = 200  # type: ignore[attr-defined]
        return resp

    def conn_request(self, conn: Any, method: str, path: str, *a: Any, **k: Any) -> None:
        self.urls.append(f"http://{conn.host}:{conn.port}{path}")
        if self.fail:
            raise OSError("stub: peer down")

    def conn_getresponse(self, conn: Any) -> Any:
        class _Resp:
            status = 200

            def read(self, n: int = -1) -> bytes:
                return b"{}"

        return _Resp()


def _install_wire(monkeypatch: pytest.MonkeyPatch, wire: _Wire) -> None:
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        lambda d, req, data=None, timeout=None: wire.opener_open(d, req, data, timeout),
    )
    monkeypatch.setattr(
        http.client.HTTPConnection, "request", lambda c, *a, **k: wire.conn_request(c, *a, **k)
    )
    monkeypatch.setattr(
        http.client.HTTPConnection, "getresponse", lambda c: wire.conn_getresponse(c)
    )


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> _Wire:
    for name in BASE_ENVS + OTHER_ENVS:
        monkeypatch.delenv(name, raising=False)
    w = _Wire()
    _install_wire(monkeypatch, w)
    # Sources that are not HTTP probes stay quiet, as in the plane-4 suite.
    for name, src in (
        ("estate_gate", "estate_gate.py"),
        ("fleet_view", "CLAIMS.json"),
        ("claude_pads_view", "claude agents --json"),
        ("desktop_surfaces_view", "tasklist"),
        ("runtime_view", "RUNTIME.md"),
        ("spaceship_host_view", "SHIP_SPACESHIP.md"),
    ):
        monkeypatch.setattr(
            sources, name, lambda src=src: Reading.unreachable(src, "test: not read")
        )
    monkeypatch.setattr(
        sources, "board", lambda *a, **k: Reading.unreachable("gh", "test: gh not run")
    )
    monkeypatch.setattr(sources, "kb_search", lambda q, limit=8: Reading.unreachable("kb", "t"))
    monkeypatch.setattr(imprint, "read", lambda: {"source": "test"})
    return w


GOLDEN_PATHS = (
    "/",
    "/healthz",
    "/v1/state",
    "/v1/belt",
    "/v1/contract",
    "/v1/coordinate",
    "/v1/sidecar",
    "/v1/plans",
    "/v1/prompts",
    "/v1/fetch?q=http://example.com/",
    "/v1/skill/S-0001",
)

#: sha256 of each body with every base URL env unset and the wire stubbed, captured
#: from main at 93959c6 (sources.py before this ticket). A reviewer can re-check by
#: restoring main's sources.py and running this test: it must stay green.
GOLDEN_SHA256: dict[str, str] = {
    "/": (
        "a861734c5f9aa69e9dbf7024a469d061a68a7baad9e65f5a9b68f713879652c9"
    ),
    "/healthz": (
        "2c71b2806f0aabbf0f33a4dd4f167b6d49b3c04eec127a02b538d38faf509b9a"
    ),
    "/v1/state": (
        "b1232724c85c3661e4b857493365e28229dd5582a6b81ce84b608d55d291f4a8"
    ),
    "/v1/belt": (
        "045050b4a348c46bad622f1ce093c8aae1b3fb776da4d8a0b8fbc5136d46d67b"
    ),
    "/v1/contract": (
        "50b1e8954325fce840b0cdb3a9bf5ca16e3250cf04dbecbd56fa3cdb05af5769"
    ),
    "/v1/coordinate": (
        "6247a981291dfcaecccb8cf085ad6f954371f0186bf9eea075c5dd468975fbf9"
    ),
    "/v1/sidecar": (
        "e88f5e8d311f855613fa85bcafee66a70434734286b008e18eb0b38e995ac8c0"
    ),
    "/v1/plans": (
        "c4de471fdd839c313ac6aae92e7ce4bafc3e37d51c5e8a8c64fea1df3a7c9ccb"
    ),
    "/v1/prompts": (
        "f1cbfea709a94f5e43a7f624759b47daad03fedeaea4acbc2545114defb3f88f"
    ),
    "/v1/fetch?q=http://example.com/": (
        "8f1cc95f8e29417e91b28754ec84e7c5b680e537298450f1695bfa1f72f3ec48"
    ),
    "/v1/skill/S-0001": (
        "96931c3efa46f63113d1c75eb9c6381ed7d1abf296df7a03f410ed36145822a1"
    ),
}
GOLDEN_URLS: list[str] = [
    "http://127.0.0.1:5000/api/healthz",
    "http://127.0.0.1:5000/api/usage?limit=1",
    "http://127.0.0.1:8010/api/engine/activity",
    "http://127.0.0.1:8010/health",
    "http://127.0.0.1:8010/health/features",
    "http://127.0.0.1:8020/crew/belt",
    "http://127.0.0.1:8020/crew/health",
    "http://127.0.0.1:8020/crew/wakes",
    "http://127.0.0.1:8020/v1/belt",
    "http://127.0.0.1:8023/health",
    "http://127.0.0.1:8023/healthz",
    "http://127.0.0.1:8023/v1/fetch?q=http%3A//example.com/",
    "http://127.0.0.1:8023/v1/plans",
    "http://127.0.0.1:8023/v1/prompts",
    "http://127.0.0.1:8030/healthz",
    "http://127.0.0.1:8030/item/S-0001",
]


def _golden_snapshot(wire: _Wire) -> tuple[dict[str, str], list[str]]:
    client = TestClient(create_app())
    digests: dict[str, str] = {}
    for path in GOLDEN_PATHS:
        sources.clear_shared_reads()
        resp = client.get(path)
        digests[path] = hashlib.sha256(
            f"{resp.status_code}\n".encode() + resp.content
        ).hexdigest()
    return digests, sorted(set(wire.urls))


def test_env_unset_payloads_and_html_are_byte_identical_to_main(wire: _Wire) -> None:
    digests, urls = _golden_snapshot(wire)
    assert urls == GOLDEN_URLS, urls
    assert digests == GOLDEN_SHA256, json.dumps(digests, indent=1)


def test_configured_docker_peer_is_probed_and_example_com_is_still_refused(
    wire: _Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NETIE_CORTEX_URL", "http://cortex-api:8010")
    ok = sources.loopback_get_json("http://cortex-api:8010/health")
    assert ok.ok is True
    assert wire.urls == ["http://cortex-api:8010/health"]

    for url in (
        "https://example.com/health",
        "http://example.com:8010/health",
        "http://cortex-api:9999/health",  # same host, other port
        "https://cortex-api:8010/health",  # same host and port, other scheme
        "http://cortex-api.evil.test:8010/health",
        "http://10.0.0.5:8010/health",
    ):
        r = sources.loopback_get_json(url)
        assert r.ok is False, url
        assert "loopback" in r.detail.lower() and "not an open proxy" in r.detail
        assert sources.loopback_get_status(url).ok is False, url
        assert sources.loopback_get_text(url).ok is False, url
    assert wire.urls == ["http://cortex-api:8010/health"], "a refusal must open no socket"


def test_every_configured_base_env_is_on_the_list(
    wire: _Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    peers = {
        "NETIE_CORTEX_URL": "http://cortex-api:8010",
        "NETIE_OPENVAULT_URL": "http://openvault:5000/",
        "NETIE_CREW_URL": "http://crew:8020",
        "NETIE_SIDECAR_URL": "https://agent-vm",
    }
    for name, url in peers.items():
        monkeypatch.setenv(name, url)
    assert sources.configured_probe_origins() == {
        ("http", "cortex-api", 8010),
        ("http", "openvault", 5000),
        ("http", "crew", 8020),
        ("https", "agent-vm", 443),
    }
    sources.cortex_view()
    sources.openvault_view()
    sources.crew_talk_view()
    sources.sidecar_view()
    hosts = {urlparse(u).hostname for u in wire.urls}
    assert hosts == {"cortex-api", "openvault", "crew", "agent-vm"}


def test_kb_and_control_urls_do_not_widen_the_list(
    wire: _Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NETIE_KB_URL", "http://kb-host:8030")
    monkeypatch.setenv("NETIE_CONTROL_URL", "http://control-host:8040")
    assert sources.configured_probe_origins() == frozenset()
    assert sources.kb_view().ok is False
    assert wire.urls == []


@pytest.mark.parametrize(
    "base",
    ["http://*.internal:8010", "http://*:8010", "http://10.0.0.0/8", "ftp://cortex-api:8010"],
)
def test_no_wildcard_no_cidr_no_other_scheme(
    wire: _Wire, monkeypatch: pytest.MonkeyPatch, base: str
) -> None:
    monkeypatch.setenv("NETIE_CORTEX_URL", base)
    for url in (
        "http://a.internal:8010/health",
        "http://10.0.0.5/health",
        "http://10.0.0.5:8010/health",
        "http://cortex-api:8010/health",
    ):
        assert sources.loopback_get_json(url).ok is False, (base, url)
    assert wire.urls == []


def test_userinfo_is_refused_named_and_never_echoed(
    wire: _Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "hunter2-not-a-real-pass"
    monkeypatch.setenv("NETIE_CORTEX_URL", f"http://user:{secret}@cortex-api:8010")
    # A base carrying credentials adds nothing to the list.
    assert sources.configured_probe_origins() == frozenset()
    for url in (
        f"http://user:{secret}@cortex-api:8010/health",
        f"http://user:{secret}@127.0.0.1:8010/health",
    ):
        for probe in (sources.loopback_get_json, sources.loopback_get_status):
            r = probe(url)
            assert r.ok is False
            assert "userinfo" in r.detail
            assert secret not in r.detail and secret not in r.source
    r = sources.cortex_view()
    assert r.ok is False
    assert "userinfo" in r.detail
    assert wire.urls == []


def test_unreachable_configured_peer_never_renders_green(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in BASE_ENVS + OTHER_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NETIE_CORTEX_URL", "http://cortex-api:8010")
    monkeypatch.setenv("NETIE_OPENVAULT_URL", "http://openvault:5000")
    down = _Wire(fail=True)
    _install_wire(monkeypatch, down)
    monkeypatch.setattr(
        sources, "board", lambda *a, **k: Reading.unreachable("gh", "test: gh not run")
    )
    monkeypatch.setattr(
        sources, "estate_gate", lambda: Reading.unreachable("estate_gate.py", "test: not run")
    )
    assert sources.cortex_view().ok is False
    assert sources.openvault_view().ok is False
    sources.clear_shared_reads()
    page = TestClient(create_app()).get("/").text
    assert "Cortex is up" not in page
    assert "Could not read this source" in page
    assert "cortex-api" in page, "the unread source must be named"
    assert any(urlparse(u).hostname == "cortex-api" for u in down.urls)


def test_a_request_cannot_choose_the_host(wire: _Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NETIE_SIDECAR_URL", "http://agent-vm:8023")
    client = TestClient(create_app())
    client.get("/v1/fetch", params={"q": "http://example.com/"})
    client.get("/v1/skill/S-0001", headers={"Host": "example.com"})
    hosts = {urlparse(u).hostname for u in wire.urls}
    assert hosts <= {"agent-vm", "127.0.0.1"}, hosts


def test_a_redirect_off_the_list_is_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A redirect is a new probe: it passes the same guard. Real loopback socket, no egress."""
    for name in BASE_ENVS + OTHER_ENVS:
        monkeypatch.delenv(name, raising=False)

    class _Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", "http://example.com/health")
            self.end_headers()

        def log_message(self, *a: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Redirect)
    t = threading.Thread(target=srv.handle_request, daemon=True)
    t.start()
    try:
        r = sources.loopback_get_json(f"http://127.0.0.1:{srv.server_port}/health", timeout=3)
    finally:
        t.join(5)
        srv.server_close()
    assert r.ok is False
    assert "redirect not followed" in r.detail
