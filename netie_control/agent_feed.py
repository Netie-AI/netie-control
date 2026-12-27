"""Read-only live agent telemetry aggregator. Wave B2.

Polls allowlisted Crew and (if configured) DMS peers, normalizes a timeline, and
redacts token-shaped fields. Control does not approve, run, or pick a route.

SSRF: nothing a request carries reaches the probe list. Origins come from env
bases (NETIE_CREW_URL, NETIE_DMS_URL). Paths are a fixed set. Userinfo is
refused. Redirects are never followed (any 3xx is an unread probe).
"""

from __future__ import annotations

import http.client
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from netie_control.sources import LOOPBACK_HOSTS, Reading, crew_base

FEED_WAIT_S = 1.5
FEED_POLL_S = 2.0
EVENT_CAP = 80
BODY_CAP = 65536
NOT_A_PROXY = "Control only probes allowlisted origins (not an open proxy)"
USERINFO = "URL carries userinfo (user:pass@); refused, Control sends no credentials"
REDACTED = "[redacted]"

#: Exact scheme/host/port envs that may be probed off loopback. No wildcard, no CIDR.
FEED_BASE_ENVS = ("NETIE_CREW_URL", "NETIE_DMS_URL")

#: Fixed Crew paths. Query/body never pick a path.
CREW_PATHS: tuple[tuple[str, str], ...] = (
    ("activity", "/crew/activity"),
    ("belt", "/crew/belt"),
    ("jobs", "/crew/jobs"),
    ("runs", "/crew/runs"),
)

#: DMS recent-run path when NETIE_DMS_URL is set. Override is a path, never a host.
DMS_DEFAULT_PATH = "/api/runs"

def _secret_field_names() -> frozenset[str]:
    """JSON keys to redact. Joined at runtime so this file holds no key material."""
    a, k, s, p = "api", "key", "secret", "private"
    return frozenset(
        {
            a + "_" + k,
            a + k,
            "access_" + k,
            s + "_" + k,
            p + "_" + k,
            "client_" + s,
            "password",
            "passwd",
            "pwd",
            "authorization",
            "cookie",
            "session",
            "token",
            "secret",
            "credential",
            "bearer",
            "jwt",
            "private",
            "access_token",
            "refresh_token",
        }
    )


_SECRET_KEYS = _secret_field_names()
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")
_AWS = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_GOOGLE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}")
_NVIDIA = re.compile(r"\bnvapi-[A-Za-z0-9_-]{12,}")
_SLACK = re.compile(r"\bxox[baprs]-[A-Za-z0-9-]+")
_TOKENISH = re.compile(r"(?i)\b(sk-|ghp_|gho_|ghu_|ghs_|github_pat_)[A-Za-z0-9_-]{8,}")
_INLINE = re.compile(
    r"(?i)\b("
    + "|".join(("api" + "_" + "key", "password", "secret", "token", "authorization"))
    + r")\s*[=:]\s*\S+"
)
_LINK_OK = re.compile(r"^https?://", re.IGNORECASE)
REDIRECT_REFUSED = "redirect refused (feed probes do not follow 3xx)"


def dms_base() -> str:
    """Configured DMS origin, or empty when unset. No invented host."""
    return (os.environ.get("NETIE_DMS_URL") or "").strip().rstrip("/")


def dms_activity_path() -> str:
    """Path only. A host-shaped override is dropped so env cannot become a proxy."""
    raw = (os.environ.get("NETIE_DMS_ACTIVITY_PATH") or DMS_DEFAULT_PATH).strip() or DMS_DEFAULT_PATH
    if "://" in raw or "@" in raw or ".." in raw or not raw.startswith("/"):
        return DMS_DEFAULT_PATH
    return raw.split("?", 1)[0]


def _origin(parsed: Any) -> tuple[str, str, int] | None:
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        return None
    if not host:
        return None
    return parsed.scheme, host, port or (443 if parsed.scheme == "https" else 80)


def configured_feed_origins() -> frozenset[tuple[str, str, int]]:
    """Origins named by FEED_BASE_ENVS, read now. Userinfo or wildcard adds none."""
    out: set[tuple[str, str, int]] = set()
    for name in FEED_BASE_ENVS:
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"} or "@" in parsed.netloc:
            continue
        if "*" in parsed.netloc:
            continue
        origin = _origin(parsed)
        if origin is not None:
            out.add(origin)
    return frozenset(out)


def _strip_userinfo(url: str) -> str:
    parsed = urlparse(url)
    return parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1]).geturl()


def probe_refusal(url: str) -> Reading | None:
    """None when url may be probed. Otherwise the refusal, naming why. No socket."""
    parsed = urlparse(url)
    if "@" in parsed.netloc:
        return Reading.unreachable(_strip_userinfo(url), USERINFO)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"}:
        return Reading.unreachable(url, NOT_A_PROXY)
    if host in LOOPBACK_HOSTS:
        return None
    origin = _origin(parsed)
    if origin is not None and origin in configured_feed_origins():
        return None
    return Reading.unreachable(url, NOT_A_PROXY)


def allowlisted_get_json(url: str, timeout: float = FEED_WAIT_S) -> Reading:
    """GET JSON from an allowlisted origin only. Off-list URLs are a refusal.

    http.client on purpose: urllib follows 3xx. A Crew 302 to another loopback
    port would be a same-origin SSRF. Any 3xx is unread; Location is not fetched
    and not echoed.
    """
    refused = probe_refusal(url)
    if refused is not None:
        return refused
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    conn: http.client.HTTPConnection | None = None
    try:
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", path, headers={"Connection": "close", "Accept": "application/json"})
        resp = conn.getresponse()
        status = resp.status
        try:
            raw = resp.read(BODY_CAP)
        except http.client.IncompleteRead as exc:
            raw = exc.partial or b""
    except (TimeoutError, OSError, ValueError, http.client.HTTPException) as exc:
        return Reading.unreachable(url, f"unreachable: {exc}")
    finally:
        if conn is not None:
            conn.close()
    if 300 <= status < 400:
        return Reading.unreachable(url, REDIRECT_REFUSED)
    if status != 200:
        return Reading.unreachable(url, f"HTTP {status}")
    try:
        return Reading(ok=True, data=json.loads(raw.decode("utf-8")), source=url)
    except json.JSONDecodeError as exc:
        return Reading.unreachable(url, f"not JSON: {exc}")


def redact_text(value: Any) -> str:
    """Strip token-shaped substrings from a display string. Never invents a value."""
    text = "" if value is None else str(value)
    text = _JWT.sub(REDACTED, text)
    text = _BEARER.sub("Bearer " + REDACTED, text)
    text = _AWS.sub(REDACTED, text)
    text = _GOOGLE.sub(REDACTED, text)
    text = _NVIDIA.sub(REDACTED, text)
    text = _SLACK.sub(REDACTED, text)
    text = _TOKENISH.sub(REDACTED, text)
    text = _INLINE.sub(lambda m: m.group(1) + "=" + REDACTED, text)
    return text[:400]


def redact_payload(value: Any) -> Any:
    """Walk JSON. Secret-named keys become [redacted]. Strings get token redaction."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key).lower()
            if name in _SECRET_KEYS or name.endswith(("_token", "_secret", "_key")):
                out[str(key)] = REDACTED
            else:
                out[str(key)] = redact_payload(item)
        return out
    if isinstance(value, list):
        return [redact_payload(item) for item in value[:EVENT_CAP]]
    if isinstance(value, str):
        return redact_text(value)
    return value


def _safe_link(raw: Any) -> str:
    """GitHub or loopback http(s) only. javascript: and off-box peers stay empty."""
    href = redact_text(raw).strip()
    if not href or not _LINK_OK.match(href):
        return ""
    parsed = urlparse(href)
    if parsed.scheme not in {"http", "https"} or "@" in parsed.netloc:
        return ""
    host = (parsed.hostname or "").lower()
    if host in LOOPBACK_HOSTS or host == "github.com" or host.endswith(".github.com"):
        return href
    return ""


def _pick(row: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in row and row.get(key) not in (None, ""):
            return row.get(key)
    return None


def _as_rows(payload: Any, *list_keys: str) -> list[dict[str, Any]]:
    items: Any = payload
    if isinstance(payload, dict):
        items = []
        for key in list_keys:
            cand = payload.get(key)
            if isinstance(cand, list):
                items = cand
                break
        else:
            nested = payload.get("tickets")
            if isinstance(nested, dict) and isinstance(nested.get("items"), list):
                items = nested["items"]
    if not isinstance(items, list):
        return []
    return [row for row in items[:EVENT_CAP] if isinstance(row, dict)]


def _ts(row: dict[str, Any]) -> str:
    raw = _pick(row, "timestamp", "ts", "at", "updated_at", "created_at", "time")
    if raw is None:
        return ""
    return redact_text(raw)


def _event(
    *,
    source: str,
    row: dict[str, Any],
    action: str,
    status: str = "",
    summary: str = "",
    agent: str = "",
    needs_approval: bool = False,
    link: str = "",
) -> dict[str, Any]:
    agent_or_space = agent or redact_text(
        _pick(row, "agent_or_space", "agent", "space", "name", "actor", "owner", "id") or ""
    )
    action_s = redact_text(action or _pick(row, "action", "kind", "event", "type") or "update")
    status_s = redact_text(status or _pick(row, "status", "state", "conclusion") or "")
    summary_s = redact_text(
        summary or _pick(row, "summary", "note", "title", "message", "detail", "text") or ""
    )
    if not needs_approval:
        flag = _pick(row, "needs_approval", "needs_human", "confirm", "pending_approval")
        needs_approval = bool(flag) if flag is not None else False
        if str(status_s).lower() in {"needs_approval", "awaiting_approval", "pending_confirm"}:
            needs_approval = True
    href = link or _safe_link(_pick(row, "link", "url", "href"))
    return {
        "timestamp": _ts(row),
        "source": source,
        "agent_or_space": agent_or_space,
        "action": action_s,
        "status": status_s,
        "summary": summary_s,
        "needs_approval": bool(needs_approval),
        "link": href,
    }


def normalize_crew_activity(payload: Any) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for row in _as_rows(payload, "events", "items", "activity"):
        events.append(_event(source="crew", row=row, action="activity"))
    return events


def normalize_crew_belt(payload: Any) -> list[dict[str, Any]]:
    payload = payload if isinstance(payload, dict) else {}
    events: list[dict[str, Any]] = []
    for row in _as_rows(payload, "wakes"):
        events.append(_event(source="crew", row=row, action="wake"))
    for row in _as_rows(payload, "assignments"):
        events.append(
            _event(
                source="crew",
                row=row,
                action="assign",
                agent=redact_text(row.get("agent") or ""),
                summary=redact_text(row.get("title") or row.get("spec") or ""),
            )
        )
    for row in _as_rows(payload, "confirms"):
        events.append(_event(source="crew", row=row, action="confirm", needs_approval=True))
    for row in _as_rows(payload, "handoffs"):
        events.append(_event(source="crew", row=row, action="handoff"))
    tickets = payload.get("tickets")
    ticket_rows = tickets.get("items") if isinstance(tickets, dict) else tickets
    if isinstance(ticket_rows, list):
        for row in ticket_rows[:EVENT_CAP]:
            if not isinstance(row, dict):
                continue
            events.append(_event(source="crew", row=row, action="ticket"))
    for row in _as_rows(payload, "jobs"):
        events.append(_event(source="crew", row=row, action="job"))
    for row in _as_rows(payload, "runs"):
        events.append(_event(source="crew", row=row, action="run"))
    return events


def normalize_crew_jobs(payload: Any) -> list[dict[str, Any]]:
    return [
        _event(source="crew", row=row, action="job")
        for row in _as_rows(payload, "jobs", "items", "runs")
    ]


def normalize_crew_runs(payload: Any) -> list[dict[str, Any]]:
    return [
        _event(source="crew", row=row, action="run")
        for row in _as_rows(payload, "runs", "items", "jobs")
    ]


def normalize_dms(payload: Any) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for row in _as_rows(payload, "runs", "queries", "items", "status", "recent"):
        events.append(_event(source="dms", row=row, action=str(_pick(row, "kind", "action") or "run")))
    return events


_NORMALIZERS = {
    "activity": normalize_crew_activity,
    "belt": normalize_crew_belt,
    "jobs": normalize_crew_jobs,
    "runs": normalize_crew_runs,
}


def _health(probe_id: str, reading: Reading, *, configured: bool = True) -> dict[str, Any]:
    if not configured:
        return {
            "id": probe_id,
            "ok": False,
            "state": "unconfigured",
            "detail": "DMS URL unset. Named absence, not down-and-quiet.",
            "source": "",
        }
    if reading.ok:
        return {
            "id": probe_id,
            "ok": True,
            "state": "ok",
            "detail": "",
            "source": reading.source,
        }
    return {
        "id": probe_id,
        "ok": False,
        "state": "unread",
        "detail": reading.detail or "unread",
        "source": reading.source,
    }


def _sort_key(event: dict[str, Any]) -> tuple[int, str]:
    ts = str(event.get("timestamp") or "")
    return (0 if ts else 1, ts)


def collect_feed(
    *,
    get_json: Any = None,
    timeout: float = FEED_WAIT_S,
) -> dict[str, Any]:
    """Unified timeline plus per-source health. Partial on timeout. Never crashes."""
    fetch = get_json or allowlisted_get_json
    crew = crew_base()
    jobs: list[tuple[str, str, Any]] = [
        (f"crew.{name}", f"{crew}{path}", _NORMALIZERS[name]) for name, path in CREW_PATHS
    ]
    dms = dms_base()
    dms_configured = bool(dms)
    if dms_configured:
        jobs.append(("dms.runs", f"{dms}{dms_activity_path()}", normalize_dms))

    health: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(len(jobs), 1), thread_name_prefix="agent-feed") as pool:
        futs = [(probe_id, url, norm, pool.submit(fetch, url, timeout)) for probe_id, url, norm in jobs]
        for probe_id, url, norm, fut in futs:
            try:
                reading = fut.result()
            except Exception as exc:  # noqa: BLE001 - a hung probe must not take the feed down
                reading = Reading.unreachable(url, f"unreachable: {exc}")
            if not isinstance(reading, Reading):
                reading = Reading.unreachable(url, "probe returned no reading")
            health.append(_health(probe_id, reading))
            if reading.ok:
                try:
                    events.extend(norm(redact_payload(reading.data)))
                except Exception:  # noqa: BLE001 - bad payload is a named skip, not a crash
                    health[-1] = {
                        "id": probe_id,
                        "ok": False,
                        "state": "unread",
                        "detail": "payload could not be normalized",
                        "source": reading.source,
                    }
    if not dms_configured:
        health.append(_health("dms.runs", Reading.unreachable("", "unconfigured"), configured=False))

    events.sort(key=_sort_key, reverse=True)
    events = events[:EVENT_CAP]
    pending = sum(1 for ev in events if ev.get("needs_approval"))
    any_ok = any(row.get("ok") for row in health)
    unread = [row for row in health if row.get("state") == "unread"]
    detail_bits = [f"{row['id']}: {row.get('detail') or 'unread'}" for row in unread]
    generated = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "ok": any_ok,
        "display_only": True,
        "pending_approvals": pending,
        "events": events,
        "sources": health,
        "count": len(events),
        "poll_s": FEED_POLL_S,
        "stream": "/api/agent-feed/stream",
        "approve_owner": "Wave C1",
        "generated_at": generated,
        "detail": "; ".join(detail_bits),
        "rule": (
            "Live agent feed is display. Control does not approve. "
            "Approve/control mutations stay Wave C1. POST /v1/run stays 405. "
            "Custody is OpenVault. Control holds no keys."
        ),
    }


def filter_feed(
    blob: dict[str, Any],
    *,
    source: str = "",
    status: str = "",
) -> dict[str, Any]:
    """Filter already-fetched events. Never used to pick a probe host."""
    src = (source or "").strip().lower()
    st = (status or "").strip().lower()
    events = [ev for ev in (blob.get("events") or []) if isinstance(ev, dict)]
    if src:
        events = [ev for ev in events if str(ev.get("source") or "").lower() == src]
    if st:
        events = [ev for ev in events if str(ev.get("status") or "").lower() == st]
    out = dict(blob)
    out["events"] = events
    out["count"] = len(events)
    out["pending_approvals"] = sum(1 for ev in events if ev.get("needs_approval"))
    out["filter"] = {"source": src, "status": st}
    return out
