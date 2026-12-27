"""Read-only NAS :8800 app health checks. Wave C2.

Probes a fixed allowlist of NAS/estate ports. GET only. Never restarts or
mutates OpenVault `:5000` or Crew `:8020`. Query/body never pick a host.
Redirects are not followed (any 3xx is down). Userinfo is refused.
"""

from __future__ import annotations

import http.client
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from netie_control.sources import LOOPBACK_HOSTS

WAIT_S = 1.5
BODY_CAP = 512
SLOW_MS = 1500
NOT_A_PROXY = "Control only probes allowlisted NAS hosts and ports (not an open proxy)"
USERINFO = "URL carries userinfo; refused, Control sends no credentials"
REDIRECT_REFUSED = "redirect refused (NAS health does not follow 3xx)"
READ_ONLY = True
#: OpenVault and Crew are health-GET only. Control never restarts them.
IMMUTABLE_PORTS = frozenset({5000, 8020})
ALLOWED_PORTS = frozenset({8800, 8310, 8311, 8320, 5000, 8020})

#: id, default_port, path, label. Paths are fixed. Host comes from env/allowlist.
DEFAULT_TARGETS: tuple[tuple[str, int, str, str], ...] = (
    ("nas-hub", 8800, "/", "NAS apps hub"),
    ("bookstack", 8310, "/", "BookStack wiki"),
    ("library", 8311, "/", "library"),
    ("owner-console", 8320, "/", "owner console"),
    ("openvault", 5000, "/health", "OpenVault"),
    ("crew", 8020, "/health", "Crew"),
)


@dataclass(frozen=True)
class Target:
    id: str
    host: str
    port: int
    path: str
    label: str
    scheme: str = "http"

    @property
    def url(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}{self.path}"


def nas_host() -> str:
    raw = (os.environ.get("NETIE_NAS_HOST") or "127.0.0.1").strip().lower()
    return raw or "127.0.0.1"


def allowed_hosts() -> frozenset[str]:
    hosts = set(LOOPBACK_HOSTS)
    hosts.add(nas_host())
    extra = (os.environ.get("NETIE_NAS_HOSTS") or "").strip()
    for part in extra.split(","):
        h = part.strip().lower()
        if not h or "*" in h or "/" in h or ":" in h or "@" in h:
            continue
        hosts.add(h)
    return frozenset(hosts)


def _origin(parsed: Any) -> tuple[str, str, int] | None:
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        return None
    if not host:
        return None
    return parsed.scheme, host, port or (443 if parsed.scheme == "https" else 80)


def refuse_url(url: str) -> str | None:
    """None when url may be GETted. Otherwise the refusal. No socket."""
    parsed = urlparse(url)
    if "@" in parsed.netloc:
        return USERINFO
    if parsed.scheme not in {"http", "https"}:
        return NOT_A_PROXY
    if "*" in parsed.netloc:
        return NOT_A_PROXY
    origin = _origin(parsed)
    if origin is None:
        return NOT_A_PROXY
    scheme, host, port = origin
    if scheme not in {"http", "https"}:
        return NOT_A_PROXY
    if host not in allowed_hosts():
        return NOT_A_PROXY
    if port not in ALLOWED_PORTS:
        return NOT_A_PROXY
    return None


def default_targets() -> list[Target]:
    host = nas_host()
    if host not in allowed_hosts():
        host = "127.0.0.1"
    return [
        Target(tid, host, port, path, label)
        for tid, port, path, label in DEFAULT_TARGETS
    ]


def target_by_id(tid: str) -> Target | None:
    want = (tid or "").strip().lower()
    for row in default_targets():
        if row.id == want:
            return row
    return None


def classify(http_status: int | None, latency_ms: int, reachable: bool) -> str:
    """healthy / degraded / down. Unknown never renders as healthy."""
    if not reachable or http_status is None:
        return "down"
    if 300 <= http_status < 400:
        return "down"
    if http_status >= 500 or http_status == 0:
        return "down"
    if 200 <= http_status < 300:
        if latency_ms >= SLOW_MS:
            return "degraded"
        return "healthy"
    if 400 <= http_status < 500:
        return "degraded"
    return "down"


def aggregate_state(states: list[str]) -> str:
    if not states:
        return "down"
    if all(s == "healthy" for s in states):
        return "healthy"
    if all(s == "down" for s in states):
        return "down"
    return "degraded"


def http_get(url: str, timeout: float = WAIT_S) -> dict[str, Any]:
    """GET one allowlisted URL. Never follows 3xx. Never POSTs. Never restarts."""
    reason = refuse_url(url)
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        port = 0
    if reason is not None:
        return {
            "ok": False,
            "url": url.split("@")[-1] if "@" in url else url,
            "http_status": None,
            "latency_ms": 0,
            "state": "down",
            "detail": reason,
            "method": "GET",
            "mutated": False,
        }
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    conn: http.client.HTTPConnection | None = None
    t0 = time.perf_counter()
    try:
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", path, headers={"Connection": "close", "Accept": "*/*"})
        resp = conn.getresponse()
        status = resp.status
        try:
            resp.read(BODY_CAP)
        except http.client.IncompleteRead:
            pass
    except (TimeoutError, OSError, ValueError, http.client.HTTPException) as exc:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "url": url,
            "http_status": None,
            "latency_ms": latency_ms,
            "state": "down",
            "detail": f"unreachable: {exc}",
            "method": "GET",
            "mutated": False,
        }
    finally:
        if conn is not None:
            conn.close()
    latency_ms = int((time.perf_counter() - t0) * 1000)
    if 300 <= status < 400:
        state = "down"
        detail = REDIRECT_REFUSED
        ok = False
    else:
        state = classify(status, latency_ms, reachable=True)
        detail = f"HTTP {status}"
        ok = state == "healthy"
    return {
        "ok": ok,
        "url": url,
        "http_status": status,
        "latency_ms": latency_ms,
        "state": state,
        "detail": detail,
        "method": "GET",
        "mutated": False,
    }


def probe_target(target: Target, *, get: Any = None) -> dict[str, Any]:
    fn = get or http_get
    row = fn(target.url)
    return {
        "id": target.id,
        "label": target.label,
        "host": target.host,
        "port": target.port,
        "path": target.path,
        "url": target.url,
        "http_status": row.get("http_status"),
        "latency_ms": int(row.get("latency_ms") or 0),
        "state": row.get("state") or "down",
        "detail": row.get("detail") or "",
        "method": "GET",
        "mutated": False,
        "immutable": target.port in IMMUTABLE_PORTS,
        "read_only": True,
    }


def collect(*, get: Any = None, target_id: str = "") -> dict[str, Any]:
    """Probe the allowlist (or one id). Read-only. Never mutates :5000 or :8020."""
    if target_id:
        one = target_by_id(target_id)
        if one is None:
            return {
                "ok": False,
                "display_only": True,
                "read_only": True,
                "mutates": False,
                "aggregate": "down",
                "detail": NOT_A_PROXY,
                "targets": [],
            }
        rows = [probe_target(one, get=get)]
    else:
        planned = default_targets()
        with ThreadPoolExecutor(max_workers=max(len(planned), 1)) as pool:
            futs = [pool.submit(probe_target, t, get=get) for t in planned]
            rows = [fut.result() for fut in futs]
    states = [str(r.get("state") or "down") for r in rows]
    agg = aggregate_state(states)
    return {
        "ok": True,
        "display_only": True,
        "read_only": True,
        "mutates": False,
        "restart": False,
        "aggregate": agg,
        "vault_owner": "OpenVault",
        "converse_owner": "Netie Crew",
        "rule": (
            "GET only. Control never restarts or mutates OpenVault :5000 or Crew :8020. "
            "Allowlisted NAS hosts/ports only."
        ),
        "targets": rows,
    }
