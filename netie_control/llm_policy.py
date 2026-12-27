"""OpenVault shared-platform LLM routing policies and spend caps. Wave C2.

Control stores owner-facing policy records (app, primary, fallback, caps) and
enforces those caps on Control's own `POST /api/ops/llm-probe` budget. OpenVault
is the sole vault and the sole runtime router: it enforces spend caps on live
`/v1/infer` traffic from DMS, Crew, and guest apps. Control does not hold
provider credentials, does not choose a live route (/v1/route stays 405), and
never binds, selects, or probes a RUMA profile.

Probe POSTs go to OpenVault `{OPENVAULT_BASE_URL}/api/probe` (mockable) and
include the policy caps so OpenVault can apply the same numbers. Control never
POSTs `/v1/infer`.
"""

from __future__ import annotations

import copy
import http.client
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger("netie_control.llm_policy")

INFERENCE_OWNER = "OpenVault"
ROUTE_OWNER = "OpenVault FreeRoute"
PROBE_PATH = "/api/probe"
PROBE_WAIT_S = 2.0
BODY_CAP = 65536
REDACTED = "[redacted]"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
NOT_A_PROXY = "Control only probes the configured OpenVault origin (not an open proxy)"
USERINFO = "URL carries userinfo; refused, Control sends no credentials"

APPS = ("dms", "crew", "crew-preview", "guest-trial")
CLAUDE_FIRST_APPS = frozenset({"dms", "crew", "crew-preview"})
GUEST_APP = "guest-trial"
PROVIDERS = frozenset({"claude", "gemini", "none"})
PAID_PROVIDERS = frozenset({"claude"})

GUEST_DAILY_MAX_USD = 1.0
GUEST_SESSION_MAX_USD = 0.25
APP_DAILY_MAX_USD = 1000.0
PROBE_COST_USD = 0.01

_RUMA = re.compile(r"(?i)(^|[^a-z0-9])ruma([^a-z0-9]|$)")
#: Cyrillic/Greek letters that fold to Latin lookalikes. Applied after NFKC.
_CONFUSABLE = str.maketrans(
    {
        "а": "a", "А": "a", "α": "a", "Α": "a",
        "е": "e", "Е": "e", "ε": "e", "Ε": "e",
        "о": "o", "О": "o", "ο": "o", "Ο": "o",
        "р": "p", "Р": "p", "ρ": "p", "Ρ": "p",
        "с": "c", "С": "c", "ϲ": "c",
        "у": "y", "У": "y", "υ": "y", "Υ": "y",
        "х": "x", "Х": "x", "χ": "x", "Χ": "x",
        "м": "m", "М": "m", "μ": "m", "Μ": "m",
        "г": "r", "Г": "r",
        "и": "u", "И": "u",
    }
)
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")
_AWS = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_GOOGLE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}")
_NVIDIA = re.compile(r"\bnvapi-[A-Za-z0-9_-]{12,}")
_TOKENISH = re.compile(r"(?i)\b(sk-|ghp_|gho_|ghu_|ghs_|github_pat_)[A-Za-z0-9_-]{8,}")

_LOCK = threading.Lock()


class RumaForbidden(Exception):
    """RUMA profile/provider is off-limits."""


class PolicyError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class CapExceeded(PolicyError):
    def __init__(self, kind: str) -> None:
        super().__init__(
            "spend_cap",
            f"guest-trial {kind} spend cap would be exceeded. Public traffic cannot burn paid credits.",
            status=429,
        )
        self.kind = kind


@dataclass
class Policy:
    app: str
    primary: str
    fallback: str
    daily_spend_cap_usd: float
    session_spend_cap_usd: float | None
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "app": self.app,
            "primary": self.primary,
            "fallback": self.fallback,
            "daily_spend_cap_usd": self.daily_spend_cap_usd,
            "session_spend_cap_usd": self.session_spend_cap_usd,
            "notes": self.notes,
            "vault_owner": INFERENCE_OWNER,
            "route_owner": ROUTE_OWNER,
            "chooses_route": False,
            "ruma_allowed": False,
        }


def _defaults() -> dict[str, Policy]:
    claude_note = "Claude-first via OpenVault. Configurable daily cap and fallback."
    guest_note = (
        "Gemini-first. Strict daily and session caps so public guest traffic "
        "cannot burn paid Claude credits. RUMA is off-limits."
    )
    return {
        "dms": Policy("dms", "claude", "gemini", 50.0, None, claude_note),
        "crew": Policy("crew", "claude", "gemini", 25.0, None, claude_note),
        "crew-preview": Policy(
            "crew-preview", "claude", "gemini", 10.0, None, claude_note
        ),
        GUEST_APP: Policy(
            GUEST_APP, "gemini", "none", GUEST_DAILY_MAX_USD, GUEST_SESSION_MAX_USD, guest_note
        ),
    }


_POLICIES: dict[str, Policy] = _defaults()
_SPEND: dict[str, dict[str, Any]] = {}


def reset_store() -> None:
    """Tests only. Production never needs this."""
    global _POLICIES, _SPEND
    with _LOCK:
        _POLICIES = _defaults()
        _SPEND = {}


def today() -> str:
    return datetime.now(UTC).date().isoformat()


def _fold_for_ruma(text: str) -> tuple[str, str]:
    """NFKC, strip format/control/marks, map confusables. Return (folded, alnum-only)."""
    chars: list[str] = []
    for ch in unicodedata.normalize("NFKC", text):
        if unicodedata.category(ch) in {"Cf", "Cc", "Mn"}:
            continue
        chars.append(ch)
    folded = "".join(chars).translate(_CONFUSABLE).lower()
    collapsed = re.sub(r"[^a-z0-9]+", "", folded)
    return folded, collapsed


def _string_has_ruma(text: str) -> bool:
    folded, collapsed = _fold_for_ruma(text)
    return bool(_RUMA.search(folded) or _RUMA.search(collapsed))


def contains_ruma(value: Any) -> bool:
    """True when any string in value names a RUMA profile/provider/slot.

    Homoglyphs, fullwidth letters, zero-width/format chars, and r.u.m.a-style
    separators are folded before the check so they cannot bypass the 403.
    """
    if value is None:
        return False
    if isinstance(value, str):
        return _string_has_ruma(value)
    if isinstance(value, dict):
        return any(contains_ruma(k) or contains_ruma(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_ruma(item) for item in value)
    return _string_has_ruma(str(value))


def assert_not_ruma(value: Any, *, where: str) -> None:
    if contains_ruma(value):
        log.warning("RUMA bind refused where=%s", where)
        raise RumaForbidden("RUMA profile is off-limits.")


def _credential_field(name: str) -> bool:
    """True when a client field looks like vault material. Shape match, not identifiers."""
    n = name.lower().replace("-", "_")
    if n in {"password", "ruma", "vault_admin", "authorization", "credential", "bearer"}:
        return True
    if "key" in n and any(part in n for part in ("api", "secret", "private", "vault", "ruma")):
        return True
    return n.endswith("_token")


def refuse_credential_fields(payload: dict[str, Any]) -> None:
    for name in payload:
        if _credential_field(str(name)):
            raise PolicyError(
                "secret_refused",
                "Control refuses vault material. OpenVault is the only vault. /v1/secrets stays 405.",
                status=400,
            )


def looks_like_secret(text: str) -> bool:
    if not text:
        return False
    return bool(
        _TOKENISH.search(text)
        or _BEARER.search(text)
        or _JWT.search(text)
        or _AWS.search(text)
        or _GOOGLE.search(text)
        or _NVIDIA.search(text)
    )


def redact_text(value: Any) -> str:
    text = "" if value is None else str(value)
    text = _JWT.sub(REDACTED, text)
    text = _BEARER.sub("Bearer " + REDACTED, text)
    text = _AWS.sub(REDACTED, text)
    text = _GOOGLE.sub(REDACTED, text)
    text = _NVIDIA.sub(REDACTED, text)
    text = _TOKENISH.sub(REDACTED, text)
    return text


def _walk_refuse_secrets(value: Any) -> None:
    if isinstance(value, str) and looks_like_secret(value):
        raise PolicyError(
            "secret_refused",
            "Control refuses vault material. OpenVault is the only vault. /v1/secrets stays 405.",
            status=400,
        )
    if isinstance(value, dict):
        for item in value.values():
            _walk_refuse_secrets(item)
    elif isinstance(value, list):
        for item in value:
            _walk_refuse_secrets(item)


def openvault_probe_base() -> str:
    for name in ("OPENVAULT_BASE_URL", "OPENVAULT_URL", "NETIE_OPENVAULT_URL"):
        raw = (os.environ.get(name) or "").strip()
        if raw:
            return raw.rstrip("/")
    return "http://127.0.0.1:5000"


def _origin(parsed: Any) -> tuple[str, str, int] | None:
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        return None
    if not host:
        return None
    return parsed.scheme, host, port or (443 if parsed.scheme == "https" else 80)


def probe_origin_ok(url: str) -> str | None:
    """None when url may be POSTed. Otherwise a refusal reason. No socket.

    Only the exact configured OpenVault origin, and only on loopback. Request
    JSON never picks a host.
    """
    parsed = urlparse(url)
    if "@" in parsed.netloc:
        return USERINFO
    if parsed.scheme not in {"http", "https"} or "*" in parsed.netloc:
        return NOT_A_PROXY
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        return NOT_A_PROXY
    want = _origin(parsed)
    have = _origin(urlparse(openvault_probe_base()))
    if want is None or have is None or want != have:
        return NOT_A_PROXY
    return None


def list_policies() -> dict[str, Any]:
    with _LOCK:
        rows = [p.to_dict() for p in _POLICIES.values()]
        spend = copy.deepcopy(_SPEND)
    return {
        "ok": True,
        "display_only": True,
        "chooses_route": False,
        "vault_owner": INFERENCE_OWNER,
        "route_owner": ROUTE_OWNER,
        "ruma_allowed": False,
        "guest_trial_daily_max_usd": GUEST_DAILY_MAX_USD,
        "guest_trial_session_max_usd": GUEST_SESSION_MAX_USD,
        "policies": rows,
        "spend": spend,
        "rule": (
            "Control stores owner policy and caps Control probe spend. "
            "OpenVault enforces the same caps on live /v1/infer from DMS/Crew/guests. "
            "RUMA is off-limits. /v1/route stays 405."
        ),
    }


def get_policy(app: str) -> Policy:
    with _LOCK:
        pol = _POLICIES.get(app)
        if pol is None:
            raise PolicyError("unknown_app", f"unknown app {app!r}", status=404)
        return copy.copy(pol)


def _normalize_provider(raw: Any, *, field: str) -> str:
    val = str(raw or "").strip().lower()
    assert_not_ruma(val, where=field)
    if val not in PROVIDERS:
        raise PolicyError("bad_provider", f"{field} must be one of {sorted(PROVIDERS)}")
    return val


def put_policy(app: str, payload: dict[str, Any]) -> Policy:
    assert_not_ruma(app, where="app")
    assert_not_ruma(payload, where="policy")
    refuse_credential_fields(payload)
    _walk_refuse_secrets(payload)
    if app not in APPS:
        raise PolicyError("unknown_app", f"unknown app {app!r}", status=404)
    current = get_policy(app)
    primary = _normalize_provider(payload.get("primary", current.primary), field="primary")
    fallback = _normalize_provider(payload.get("fallback", current.fallback), field="fallback")
    if primary == "none":
        raise PolicyError("bad_provider", "primary cannot be none")
    if app in CLAUDE_FIRST_APPS:
        if "primary" in payload and primary != "claude":
            raise PolicyError(
                "claude_first",
                "dms, crew, and crew-preview stay Claude-first via OpenVault. "
                "Daily cap and fallback are configurable.",
            )
        primary = "claude"
    if app == GUEST_APP:
        if primary in PAID_PROVIDERS or fallback in PAID_PROVIDERS:
            raise PolicyError(
                "guest_trial_paid_route",
                "guest-trial is gemini-first. Paid Claude routing is refused so guests cannot burn credits.",
                status=403,
            )
        if primary != "gemini":
            raise PolicyError(
                "guest_trial_paid_route",
                "guest-trial primary must stay gemini.",
                status=403,
            )
    daily_f = _finite_cap(
        payload.get("daily_spend_cap_usd", current.daily_spend_cap_usd),
        "daily_spend_cap_usd",
    )
    ceiling = GUEST_DAILY_MAX_USD if app == GUEST_APP else APP_DAILY_MAX_USD
    if daily_f <= 0 or daily_f > ceiling:
        raise PolicyError(
            "spend_cap_invalid",
            f"daily_spend_cap_usd must be > 0 and <= {ceiling}",
        )
    session_cap: float | None = current.session_spend_cap_usd
    if "session_spend_cap_usd" in payload:
        raw_s = payload.get("session_spend_cap_usd")
        if raw_s is None:
            if app == GUEST_APP:
                raise PolicyError(
                    "spend_cap_invalid",
                    "guest-trial requires a session spend cap",
                )
            session_cap = None
        else:
            session_cap = _finite_cap(raw_s, "session_spend_cap_usd")
    if app == GUEST_APP and (
        session_cap is None or session_cap <= 0 or session_cap > GUEST_SESSION_MAX_USD
    ):
        raise PolicyError(
            "spend_cap_invalid",
            f"guest-trial session_spend_cap_usd must be > 0 and <= {GUEST_SESSION_MAX_USD}",
        )
    notes = current.notes
    if "notes" in payload:
        notes = redact_text(str(payload.get("notes") or ""))[:240]
    updated = Policy(app, primary, fallback, round(daily_f, 4), session_cap, notes)
    with _LOCK:
        _POLICIES[app] = updated
    return updated


def _finite_cap(value: Any, field: str) -> float:
    """Parse a spend cap. Reject bools and non-finite values before store."""
    if isinstance(value, bool) or value is None:
        raise PolicyError("spend_cap_invalid", f"{field} must be a finite number")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise PolicyError("spend_cap_invalid", f"{field} must be a finite number") from exc
    if not math.isfinite(parsed):
        raise PolicyError("spend_cap_invalid", f"{field} must be a finite number")
    return parsed


def _spend_row(app: str) -> dict[str, Any]:
    day = today()
    row = _SPEND.get(app)
    if row is None or row.get("day") != day:
        row = {"day": day, "daily_usd": 0.0, "sessions": {}}
        _SPEND[app] = row
    return row


def remaining_caps(app: str, session_id: str) -> dict[str, float | None]:
    pol = get_policy(app)
    with _LOCK:
        row = _spend_row(app)
        daily_used = float(row["daily_usd"])
        session_used = float((row["sessions"] or {}).get(session_id) or 0.0)
    return {
        "daily_used_usd": daily_used,
        "daily_remaining_usd": round(pol.daily_spend_cap_usd - daily_used, 4),
        "session_used_usd": session_used,
        "session_remaining_usd": (
            None
            if pol.session_spend_cap_usd is None
            else round(pol.session_spend_cap_usd - session_used, 4)
        ),
    }


def record_spend(app: str, amount: float, session_id: str) -> None:
    if amount <= 0:
        return
    with _LOCK:
        _apply_spend_locked(app, session_id, amount)


def check_caps(app: str, session_id: str, extra: float) -> None:
    pol = get_policy(app)
    with _LOCK:
        _assert_fits_locked(app, session_id, extra, pol)


def _assert_fits_locked(app: str, session_id: str, extra: float, pol: Policy) -> None:
    """Caller holds `_LOCK`."""
    row = _spend_row(app)
    daily_left = pol.daily_spend_cap_usd - float(row["daily_usd"])
    if extra > daily_left + 1e-9:
        raise CapExceeded("daily")
    if pol.session_spend_cap_usd is not None:
        session_used = float((row["sessions"] or {}).get(session_id) or 0.0)
        if extra > pol.session_spend_cap_usd - session_used + 1e-9:
            raise CapExceeded("session")


def _apply_spend_locked(app: str, session_id: str, amount: float) -> None:
    """Caller holds `_LOCK`. Amount may be negative to roll a reservation back."""
    row = _spend_row(app)
    row["daily_usd"] = round(max(0.0, float(row["daily_usd"]) + amount), 4)
    sessions = row["sessions"]
    sessions[session_id] = round(max(0.0, float(sessions.get(session_id) or 0.0) + amount), 4)


def reserve_probe_spend(app: str, session_id: str, amount: float) -> Policy:
    """Atomically check caps and reserve `amount`. Caller must release on probe error."""
    with _LOCK:
        pol = _POLICIES.get(app)
        if pol is None:
            raise PolicyError("unknown_app", f"unknown app {app!r}", status=404)
        copied = copy.copy(pol)
        _assert_fits_locked(app, session_id, amount, copied)
        _apply_spend_locked(app, session_id, amount)
        return copied


def release_probe_spend(app: str, session_id: str, amount: float) -> None:
    if amount <= 0:
        return
    with _LOCK:
        _apply_spend_locked(app, session_id, -amount)


def slim_probe_result(payload: Any, *, latency_ms: int) -> dict[str, Any]:
    """Keep routing facts only. Drop anything that could name a credential."""
    data = payload if isinstance(payload, dict) else {}
    provider = redact_text(data.get("provider") or data.get("primary") or "")[:40]
    model = redact_text(data.get("model") or "")[:80]
    status = redact_text(data.get("status") or "ok")[:40]
    raw_lat = data.get("latency_ms")
    try:
        lat = int(raw_lat)
    except (TypeError, ValueError):
        lat = latency_ms
    out = {
        "provider": provider,
        "model": model,
        "latency_ms": max(lat, 0),
        "status": status or "ok",
    }
    if contains_ruma(out):
        log.warning("RUMA bind refused where=openvault-probe-result")
        raise RumaForbidden("RUMA profile is off-limits.")
    return out


def call_openvault_probe(payload: dict[str, Any]) -> dict[str, Any]:
    """POST a lightweight routing test to OpenVault. GET-only against NAS. Mockable.

    Uses http.client so 3xx is not followed (a loopback 302 to another port is SSRF).
    """
    base = openvault_probe_base()
    url = f"{base}{PROBE_PATH}"
    reason = probe_origin_ok(url)
    if reason is not None:
        raise PolicyError("ssrf", reason, status=400)
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or PROBE_PATH
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode()
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Connection": "close",
        "Content-Length": str(len(body)),
    }
    conn: http.client.HTTPConnection | None = None
    t0 = time.perf_counter()
    try:
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=PROBE_WAIT_S)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=PROBE_WAIT_S)
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        status = resp.status
        try:
            raw = resp.read(BODY_CAP)
        except http.client.IncompleteRead as exc:
            raw = exc.partial or b""
    except (TimeoutError, OSError, ValueError, http.client.HTTPException) as exc:
        raise PolicyError("openvault_unread", f"OpenVault probe unread: {exc}", status=503) from exc
    finally:
        if conn is not None:
            conn.close()
    latency_ms = int((time.perf_counter() - t0) * 1000)
    if 300 <= status < 400:
        raise PolicyError("ssrf", "redirect refused (probe does not follow 3xx)", status=502)
    if status >= 500:
        raise PolicyError("openvault_unread", f"OpenVault probe HTTP {status}", status=503)
    if status == 403:
        log.warning("RUMA bind refused where=openvault-http-403")
        raise RumaForbidden("RUMA profile is off-limits.")
    if status != 200:
        raise PolicyError("openvault_unread", f"OpenVault probe HTTP {status}", status=502)
    try:
        parsed_json = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PolicyError("openvault_unread", f"OpenVault probe not JSON: {exc}", status=503) from exc
    return slim_probe_result(parsed_json, latency_ms=latency_ms)


def run_probe(payload: dict[str, Any]) -> dict[str, Any]:
    """Owner-facing routing test. OpenVault executes. Control never sees a credential.

    Control atomically reserves this probe against the policy budget, then
    forwards the same daily/session caps to OpenVault. OpenVault enforces
    those caps on live `/v1/infer`. A failed probe rolls the reservation back.
    """
    refuse_credential_fields(payload)
    _walk_refuse_secrets(payload)
    assert_not_ruma(payload, where="llm-probe")
    app = str(payload.get("app") or "").strip().lower()
    if not app:
        raise PolicyError("unknown_app", "app is required")
    assert_not_ruma(app, where="app")
    if app not in APPS:
        raise PolicyError("unknown_app", f"unknown app {app!r}", status=404)
    override = payload.get("provider") or payload.get("primary") or payload.get("profile")
    if override is not None:
        assert_not_ruma(override, where="provider")
        over = str(override).strip().lower()
        if app == GUEST_APP and over in PAID_PROVIDERS:
            raise PolicyError(
                "guest_trial_paid_route",
                "guest-trial is gemini-first. Paid Claude routing is refused so guests cannot burn credits.",
                status=403,
            )
    session_id = redact_text(str(payload.get("session_id") or "default"))[:80] or "default"
    pol = reserve_probe_spend(app, session_id, PROBE_COST_USD)
    outbound = {
        "app": app,
        "primary": pol.primary,
        "fallback": pol.fallback,
        "kind": "routing_probe",
        "daily_spend_cap_usd": pol.daily_spend_cap_usd,
        "session_spend_cap_usd": pol.session_spend_cap_usd,
    }
    try:
        result = call_openvault_probe(outbound)
        if app == GUEST_APP and str(result.get("provider") or "").lower() in PAID_PROVIDERS:
            raise PolicyError(
                "guest_trial_paid_route",
                "guest-trial is gemini-first. Paid Claude routing is refused so guests cannot burn credits.",
                status=403,
            )
    except Exception:
        # Roll the reservation back on any probe failure, then re-raise.
        release_probe_spend(app, session_id, PROBE_COST_USD)
        raise
    caps = remaining_caps(app, session_id)
    return {
        "ok": True,
        "display_only": False,
        "chooses_route": False,
        "vault_owner": INFERENCE_OWNER,
        "app": app,
        "provider": result["provider"],
        "model": result["model"],
        "latency_ms": result["latency_ms"],
        "status": result["status"],
        "primary": pol.primary,
        "fallback": pol.fallback,
        "spend": caps,
        "rule": (
            "Probe budget is reserved in Control, then forwarded to OpenVault. "
            "OpenVault enforces the same caps on live /v1/infer. "
            "Control did not pick a live customer route."
        ),
    }
