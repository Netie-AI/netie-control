"""Ticket 3.1: Cloudflare Access JWT at the origin. Off unless both env vars are set.

No network: the RSA key pair is generated here at test time and the team's certs are
served from a stub fetcher. No key material is committed.
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from netie_control import access_guard, imprint
from netie_control.app import FORBIDDEN, create_app

TEAM = "example-team"
HOST = "example-team.cloudflareaccess.com"
ISS = f"https://{HOST}"
AUD = "test-aud-0123456789abcdef"
KID = "test-kid-1"
CERTS_URL = f"https://{HOST}/cdn-cgi/access/certs"
GOLDEN = Path(__file__).parent / "golden" / "access_guard_off.json"


def _new_rsa() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNER = _new_rsa()
STRANGER = _new_rsa()


def _jwks(*pairs: tuple[str, rsa.RSAPrivateKey]) -> bytes:
    keys = []
    for kid, k in pairs:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(k.public_key()))
        jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
        keys.append(jwk)
    return json.dumps({"keys": keys}).encode()


def _token(
    *,
    signer: rsa.RSAPrivateKey = SIGNER,
    kid: str = KID,
    aud: Any = (AUD,),
    iss: str = ISS,
    exp_in: int = 300,
    **extra: Any,
) -> str:
    now = int(time.time())
    claims = {"aud": list(aud) if isinstance(aud, tuple) else aud, "iss": iss,
              "iat": now, "nbf": now, "exp": now + exp_in, "email": "op@example.com"}
    claims.update(extra)
    return jwt.encode(claims, signer, algorithm="RS256", headers={"kid": kid})


@pytest.fixture
def fetches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stub cert server. Records every URL asked for; never touches the network."""
    seen: list[str] = []

    def _fetch(url: str) -> bytes:
        seen.append(url)
        return _jwks((KID, SIGNER))

    monkeypatch.setattr(access_guard, "_urllib_fetch", _fetch)
    return seen


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch, fetches: list[str]) -> TestClient:
    monkeypatch.setenv(access_guard.ENV_TEAM, TEAM)
    monkeypatch.setenv(access_guard.ENV_AUD, AUD)
    return TestClient(create_app())


def _hdr(token: str) -> dict[str, str]:
    return {"Cf-Access-Jwt-Assertion": token}


# --- off -------------------------------------------------------------------------------


def test_off_is_byte_identical_to_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """Golden captured from main before this change: status, headers and body bytes."""
    monkeypatch.delenv(access_guard.ENV_TEAM, raising=False)
    monkeypatch.delenv(access_guard.ENV_AUD, raising=False)
    monkeypatch.setattr(imprint, "read", lambda: {"commit": "golden", "source": "golden"})
    app = create_app()
    assert not any(m.cls is access_guard.AccessGuard for m in app.user_middleware)
    client = TestClient(app)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert len(golden) == 9
    for want in golden:
        r = client.request(want["method"], want["path"], headers={"accept-encoding": "gzip"})
        got = {
            "status": r.status_code,
            "headers": [[k, v] for k, v in r.headers.multi_items()],
            "body": r.content,
        }
        assert got == {
            "status": want["status"],
            "headers": want["headers"],
            "body": base64.b64decode(want["body_b64"]),
        }, f"{want['method']} {want['path']} differs from main with the guard off"


def test_off_ignores_a_bogus_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(access_guard.ENV_TEAM, raising=False)
    monkeypatch.delenv(access_guard.ENV_AUD, raising=False)
    r = TestClient(create_app()).get("/openapi.json", headers=_hdr("garbage"))
    assert r.status_code == 200


# --- half-configured -------------------------------------------------------------------


@pytest.mark.parametrize("only", [access_guard.ENV_TEAM, access_guard.ENV_AUD])
def test_half_configured_refuses_to_start(monkeypatch: pytest.MonkeyPatch, only: str) -> None:
    monkeypatch.delenv(access_guard.ENV_TEAM, raising=False)
    monkeypatch.delenv(access_guard.ENV_AUD, raising=False)
    monkeypatch.setenv(only, TEAM if only == access_guard.ENV_TEAM else AUD)
    with pytest.raises(access_guard.AccessConfigError, match="half-configured"):
        create_app()


def test_team_domain_must_be_cloudflareaccess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(access_guard.ENV_TEAM, "evil.example.com")
    monkeypatch.setenv(access_guard.ENV_AUD, AUD)
    with pytest.raises(access_guard.AccessConfigError):
        create_app()


@pytest.mark.parametrize(
    "raw", ["example-team", "example-team.cloudflareaccess.com",
            "https://example-team.cloudflareaccess.com/", " Example-Team "],
)
def test_team_domain_forms_normalise(raw: str) -> None:
    assert access_guard.team_host(raw) == HOST


# --- on --------------------------------------------------------------------------------


def test_on_without_header_403(on: TestClient) -> None:
    r = on.get("/openapi.json")
    assert r.status_code == 403
    assert "missing Cf-Access-Jwt-Assertion" in r.text
    assert "Traceback" not in r.text


def test_on_valid_token_200(on: TestClient, fetches: list[str]) -> None:
    r = on.get("/openapi.json", headers=_hdr(_token()))
    assert r.status_code == 200
    assert fetches == [CERTS_URL], "the cert URL is fixed to the team domain"


def test_on_wrong_aud_403(on: TestClient) -> None:
    tok = _token(aud=("some-other-app",))
    r = on.get("/openapi.json", headers=_hdr(tok))
    assert r.status_code == 403
    assert "audience" in r.text
    assert tok not in r.text, "the token is never echoed"


def test_on_wrong_issuer_403(on: TestClient) -> None:
    r = on.get("/openapi.json", headers=_hdr(_token(iss="https://other.cloudflareaccess.com")))
    assert r.status_code == 403
    assert "issuer" in r.text


def test_on_expired_403(on: TestClient) -> None:
    r = on.get("/openapi.json", headers=_hdr(_token(exp_in=-(access_guard.LEEWAY_S + 60))))
    assert r.status_code == 403
    assert "expired" in r.text


def test_on_expiry_inside_leeway_passes(on: TestClient) -> None:
    r = on.get("/openapi.json", headers=_hdr(_token(exp_in=-5)))
    assert r.status_code == 200


def test_on_not_yet_valid_403(on: TestClient) -> None:
    future = int(time.time()) + access_guard.LEEWAY_S + 600
    r = on.get("/openapi.json", headers=_hdr(_token(nbf=future, exp_in=3600)))
    assert r.status_code == 403
    assert "not yet valid" in r.text


def test_on_wrong_signer_403(on: TestClient) -> None:
    """Right kid, wrong private key: the signature must not verify."""
    tok = _token(signer=STRANGER)
    r = on.get("/openapi.json", headers=_hdr(tok))
    assert r.status_code == 403
    assert "signature" in r.text
    assert tok not in r.text


def test_on_unknown_kid_403(on: TestClient) -> None:
    r = on.get("/openapi.json", headers=_hdr(_token(signer=STRANGER, kid="not-ours")))
    assert r.status_code == 403
    assert "signing key" in r.text


@pytest.mark.parametrize("alg", ["HS256", "none"])
def test_on_non_rs256_403(on: TestClient, alg: str) -> None:
    claims = {"aud": [AUD], "iss": ISS, "exp": int(time.time()) + 300}
    key = "x" * 32 if alg == "HS256" else None
    tok = jwt.encode(claims, key, algorithm=alg, headers={"kid": KID})
    r = on.get("/openapi.json", headers=_hdr(tok))
    assert r.status_code == 403
    assert "RS256" in r.text


def test_on_malformed_403(on: TestClient) -> None:
    r = on.get("/openapi.json", headers=_hdr("not.a.jwt"))
    assert r.status_code == 403
    assert "malformed" in r.text
    assert "not.a.jwt" not in r.text


def test_on_healthz_open(on: TestClient) -> None:
    r = on.get("/healthz")
    assert r.status_code == 200
    assert r.json()["plane"] == 4


def test_on_root_and_unknown_routes_guarded(on: TestClient) -> None:
    for path in ("/", "/v1/state", "/no-such-route", "/healthz/", "/docs"):
        assert on.get(path).status_code == 403, path


def test_on_wave_b1_admin_routes_are_guarded(on: TestClient) -> None:
    tok = _token()
    paths = ("/admin", "/v1/crm/accounts", "/v1/llm-routing", "/v1/invite/preview-token")
    for path in paths:
        denied = on.get(path)
        assert denied.status_code == 403, path
        assert "Forbidden" in denied.text
        through = on.get(path, headers=_hdr(tok))
        assert through.status_code != 403, path


@pytest.mark.parametrize("path", sorted(FORBIDDEN))
def test_on_forbidden_routes_still_405_under_valid_token(on: TestClient, path: str) -> None:
    for verb in ("get", "post", "delete"):
        r = getattr(on, verb)(path, headers=_hdr(_token()))
        assert r.status_code == 405, f"{verb.upper()} {path}"
        body = r.json()
        assert body["code"] == "not_this_plane"
        assert body["owner"] == FORBIDDEN[path]["owner"]


@pytest.mark.parametrize("path", sorted(FORBIDDEN))
def test_on_forbidden_routes_without_token_are_403(on: TestClient, path: str) -> None:
    assert on.get(path).status_code == 403


# --- cert fetch ------------------------------------------------------------------------


def test_cert_fetch_failure_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(url: str) -> bytes:
        raise OSError("network unreachable")

    monkeypatch.setattr(access_guard, "_urllib_fetch", _down)
    monkeypatch.setenv(access_guard.ENV_TEAM, TEAM)
    monkeypatch.setenv(access_guard.ENV_AUD, AUD)
    r = TestClient(create_app()).get("/openapi.json", headers=_hdr(_token()))
    assert r.status_code == 403
    assert "certs unreadable" in r.text
    assert CERTS_URL in r.text
    assert "fail closed" in r.text


def test_cert_garbage_fails_closed() -> None:
    cache = access_guard.CertCache(HOST, fetch=lambda url: b"<html>not json</html>")
    with pytest.raises(access_guard.CertsUnreadable):
        cache.keys()


def test_certs_cached_for_ttl_then_refetched() -> None:
    now = [1000.0]
    calls: list[str] = []

    def _fetch(url: str) -> bytes:
        calls.append(url)
        return _jwks((KID, SIGNER))

    cache = access_guard.CertCache(HOST, fetch=_fetch, ttl_s=600, clock=lambda: now[0])
    assert set(cache.keys()) == {KID}
    now[0] += 599
    cache.keys()
    assert len(calls) == 1
    now[0] += 2
    cache.keys()
    assert calls == [CERTS_URL, CERTS_URL]


def test_failed_refresh_does_not_serve_stale_certs() -> None:
    now = [0.0]
    up = [True]

    def _fetch(url: str) -> bytes:
        if not up[0]:
            raise OSError("down")
        return _jwks((KID, SIGNER))

    cache = access_guard.CertCache(HOST, fetch=_fetch, ttl_s=10, clock=lambda: now[0])
    cache.keys()
    up[0] = False
    now[0] += 11
    with pytest.raises(access_guard.CertsUnreadable):
        cache.keys()
