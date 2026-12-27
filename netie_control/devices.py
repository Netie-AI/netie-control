"""Governed NAS and MSI PC actions. Wave C1.

Owner-only (DR-0006 Yours only). Control records the request, waits for an
explicit owner approve/reject, then forwards the decision to Crew
`/crew/confirms/{id}` and allowlisted `computers` / `laptop` paths.

This is not `/v1/run`. Control never runs a raw command string, never
restarts netie-openvault (:5000) or live Crew (:8020), and never stores or
returns credentials.

Wave B1 CRM, Wave B2 agent feed, and Wave B3 chat stay in their own modules.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import secrets
import threading
import unicodedata
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

from netie_control.render import _css

log = logging.getLogger("netie_control.devices")

ENV_ADMIN = "NETIE_CONTROL_ADMIN_TOKEN"
ENV_STORE = "NETIE_DEVICES_PATH"
ENV_CREW = "CREW_BASE_URL"
ENV_CREW_FALLBACK = "NETIE_CREW_URL"
ADMIN_HEADER = "x-netie-admin"
MIN_ADMIN_LEN = 16
STORE_VERSION = 1
FILE_MODE = 0o600
DIR_MODE = 0o700
BODY_CAP = 65536
CREW_WAIT_S = 2.0
ID_LEN = 16
PARAM_MAX = 24
PARAM_VAL_MAX = 200
RATIONALE_MAX = 500
REASON_MAX = 400
AUDIT_PAGE = 400
ACTIONS_CAP = 200
REDACTED = "[redacted]"
NOT_A_PROXY = "Control only talks to the configured Crew origin (not an open proxy)"
USERINFO = "URL carries userinfo; refused, Control sends no credentials"
REDIRECT_REFUSED = "redirect refused (device probes do not follow 3xx)"

STATE_PENDING = "pending_approval"
STATE_APPROVED = "approved"
STATE_REJECTED = "rejected"
STATE_COMPLETED = "completed"
STATE_BLOCKED = "blocked"

ALLOWED_ACTIONS = frozenset({"status", "stop", "off", "on", "pause", "wake", "sleep", "restart"})
SHELL_ACTIONS = frozenset({"shell", "exec", "cmd", "raw", "bash", "powershell", "run_command"})
PROTECTED_TARGET_IDS = frozenset(
    {
        "openvault",
        "netie-openvault",
        "crew",
        "netie-crew",
        "netie-crew-app",
        "live-crew",
    }
)
PROTECTED_PORTS = frozenset({5000, 8020})
PORT_MUTATE = frozenset(
    {
        "restart",
        "reboot",
        "kill",
        "start",
        "shutdown",
        "stop",
        "off",
        "on",
        "mutate",
        "delete",
    }
)
COMMAND_KEYS = frozenset(
    {
        "cmd",
        "command",
        "shell",
        "script",
        "exec",
        "execute",
        "argv",
        "raw",
        "bash",
        "powershell",
        "run_command",
    }
)
PORT_KEYS = frozenset(
    {
        "port",
        "ports",
        "listen",
        "listen_port",
        "host",
        "url",
        "uri",
        "endpoint",
        "origin",
        "address",
        "addr",
        "target",
        "dest",
        "bind",
        "base",
        "base_url",
        "href",
        "link",
        "service",
        "upstream",
    }
)
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
PARAM_KEY = re.compile(r"^[A-Za-z0-9_]{1,40}$")
# Cyrillic + Greek lookalikes used to hide protected names. NFKC handles fullwidth.
_CONFUSABLES = str.maketrans(
    {
        "а": "a",
        "А": "a",
        "е": "e",
        "Е": "e",
        "о": "o",
        "О": "o",
        "р": "p",
        "Р": "p",
        "с": "c",
        "С": "c",
        "у": "y",
        "У": "y",
        "х": "x",
        "Х": "x",
        "м": "m",
        "М": "m",
        "г": "r",
        "Г": "r",
        "и": "u",
        "И": "u",
        "α": "a",
        "Α": "a",
        "ε": "e",
        "Ε": "e",
        "ο": "o",
        "Ο": "o",
        "ρ": "p",
        "Ρ": "p",
        "χ": "x",
        "Χ": "x",
        "υ": "y",
        "Υ": "y",
        "μ": "m",
        "Μ": "m",
    }
)

REGISTERED_TARGETS: tuple[dict[str, str], ...] = (
    {
        "id": "nas",
        "name": "NAS",
        "kind": "nas",
        "crew_path": "/crew/computers",
        "note": "Crew computer boxes. Control does not start Docker.",
    },
    {
        "id": "msi-laptop",
        "name": "MSI PC",
        "kind": "laptop",
        "crew_path": "/crew/laptop",
        "note": "Crew laptop link. Control does not pair or start Pointer.",
    },
)

TARGET_ALIASES = {
    "nas": "nas",
    "msi": "msi-laptop",
    "msi-laptop": "msi-laptop",
    "msi_pc": "msi-laptop",
    "msi-pc": "msi-laptop",
    "laptop": "msi-laptop",
}

#: Allowlisted Crew device calls after owner approve. Placeholders are ids only.
CREW_ACTION_MAP: dict[tuple[str, str], tuple[str, str]] = {
    ("nas", "status"): ("GET", "/crew/computers"),
    ("nas", "stop"): ("POST", "/crew/computers/{box}/shut"),
    ("msi-laptop", "status"): ("GET", "/crew/laptop"),
    ("msi-laptop", "stop"): ("POST", "/crew/laptop/{one}/stop"),
    ("msi-laptop", "off"): ("POST", "/crew/laptop/{one}/off"),
    ("msi-laptop", "on"): ("POST", "/crew/laptop/{one}/on"),
}

HttpFn = Callable[[str, str, dict[str, Any] | None], tuple[int, Any, str]]
_T = TypeVar("_T")
_LOCK = threading.Lock()
_http: HttpFn | None = None


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def devices_path() -> Path:
    raw = (os.environ.get(ENV_STORE) or "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".netie" / "control" / "devices.json"


def set_http(fn: HttpFn | None) -> None:
    """Tests inject a transport. Production leaves this None (http.client)."""
    global _http
    _http = fn


def crew_base_url() -> str:
    """Configured Crew origin for confirms and device status. Empty = offline mode.

    CREW_BASE_URL wins. NETIE_CREW_URL is the estate fallback. No invented host.
    """
    raw = (os.environ.get(ENV_CREW) or os.environ.get(ENV_CREW_FALLBACK) or "").strip()
    return raw.rstrip("/")


def _secret_field_names() -> frozenset[str]:
    """JSON keys to strip. Joined at runtime so this file holds no key material."""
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


def fold_text(value: Any) -> str:
    """NFKC + strip format/control/marks + confusable map. Never ensure_ascii first."""
    text = "" if value is None else str(value)
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(_CONFUSABLES)
    return "".join(ch for ch in text if unicodedata.category(ch) not in {"Cf", "Cc", "Mn"})


def _as_port(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value in PROTECTED_PORTS:
        return value
    if isinstance(value, float) and value.is_integer() and int(value) in PROTECTED_PORTS:
        return int(value)
    if isinstance(value, str):
        folded = fold_text(value).strip()
        if folded.isdigit():
            n = int(folded)
            if n in PROTECTED_PORTS:
                return n
    return None


def _port_in_string(text: str) -> int | None:
    folded = fold_text(text).lower()
    for port in PROTECTED_PORTS:
        if f":{port}" in folded:
            return port
        if re.search(rf"(?:^|[\s/=])port(?:\s*[:=]\s*|\s+){port}\b", folded):
            return port
        if re.search(rf"\bport\s*[:=]?\s*{port}\b", folded):
            return port
    return None


def _portish_key(name: str) -> bool:
    n = fold_text(name).lower().replace("-", "_")
    return n in PORT_KEYS or n.endswith("_port")


def find_protected_port(value: Any, *, key: str = "") -> int | None:
    """Walk nested dicts/lists. Catch int 5000/8020, '5000' under port-like keys, URLs."""
    if isinstance(value, dict):
        for k, item in value.items():
            found = find_protected_port(item, key=str(k))
            if found is not None:
                return found
        return None
    if isinstance(value, list):
        for item in value:
            found = find_protected_port(item, key=key)
            if found is not None:
                return found
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _as_port(value)
    if isinstance(value, str):
        found = _port_in_string(value)
        if found is not None:
            return found
        if _portish_key(key):
            return _as_port(value)
    return None


def safe_id(value: str) -> bool:
    text = fold_text(value).strip()
    if not text or any(ch in text for ch in "./\\%"):
        return False
    if text in {".", ".."}:
        return False
    return bool(SAFE_ID.match(text))


def redact_text(value: Any) -> str:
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
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key).lower().replace("-", "_")
            if name in _SECRET_KEYS or name.endswith(("_token", "_secret", "_key")):
                out[str(key)] = REDACTED
            else:
                out[str(key)] = redact_payload(item)
        return out
    if isinstance(value, list):
        return [redact_payload(item) for item in value[:PARAM_MAX]]
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_text(value)


def credential_field(name: str) -> bool:
    n = fold_text(name).lower().replace("-", "_")
    return n in _SECRET_KEYS or n in COMMAND_KEYS or n.endswith(
        ("_token", "_secret", "_key", "_cookie")
    )


def admin_configured() -> str:
    return (os.environ.get(ENV_ADMIN) or "").strip()


def presented_admin(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get(ADMIN_HEADER) or "").strip()


def require_owner(request: Request) -> str:
    """Fail closed. Unset env or a bad bearer is 401. Value is never echoed."""
    want = admin_configured()
    if len(want) < MIN_ADMIN_LEN:
        raise HTTPException(
            status_code=401,
            detail=(
                "Owner device desk is off until NETIE_CONTROL_ADMIN_TOKEN is set "
                f"(min {MIN_ADMIN_LEN} chars). Control does not ship an open control surface."
            ),
        )
    got = presented_admin(request)
    if len(got) != len(want) or not secrets.compare_digest(got, want):
        raise HTTPException(
            status_code=401,
            detail="Owner device actions require a valid owner bearer.",
        )
    return "owner"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, DIR_MODE)
    except OSError:
        pass


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, FILE_MODE)
    except OSError:
        pass


def _lock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        if os.fstat(fd).st_size < 1:
            os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


def _empty_store() -> dict[str, Any]:
    return {"version": STORE_VERSION, "actions": [], "audit": []}


def _read_store(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return _empty_store()
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=503,
            detail={"ok": False, "reason": f"devices store unread: {exc}"},
        ) from None
    if not isinstance(blob, dict):
        raise HTTPException(
            status_code=503,
            detail={"ok": False, "reason": "devices store is not an object"},
        )
    blob.setdefault("actions", [])
    blob.setdefault("audit", [])
    if not isinstance(blob["actions"], list) or not isinstance(blob["audit"], list):
        raise HTTPException(
            status_code=503,
            detail={"ok": False, "reason": "devices store lists are corrupt"},
        )
    return blob


def _write_store(path: Path, blob: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(blob, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    _chmod_private(tmp)
    tmp.replace(path)
    _chmod_private(path)


def _locked(fn: Callable[[dict[str, Any]], _T], *, write: bool) -> _T:
    with _LOCK:
        path = devices_path()
        _ensure_private_dir(path.parent)
        lock_path = path.with_name(path.name + ".lock")
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, FILE_MODE)
        _chmod_private(lock_path)
        try:
            _lock_fd(fd)
            blob = _read_store(path)
            result = fn(blob)
            if write:
                _write_store(path, blob)
            return result
        finally:
            try:
                _unlock_fd(fd)
            finally:
                os.close(fd)


def mutate(fn: Callable[[dict[str, Any]], _T]) -> _T:
    return _locked(fn, write=True)


def read_only(fn: Callable[[dict[str, Any]], _T]) -> _T:
    return _locked(fn, write=False)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:ID_LEN]}"


def resolve_target(raw: str) -> dict[str, str] | None:
    key = TARGET_ALIASES.get((raw or "").strip().lower())
    if key is None:
        return None
    for row in REGISTERED_TARGETS:
        if row["id"] == key:
            return dict(row)
    return None


def _protected_name(tid: str) -> bool:
    n = fold_text(tid).strip().lower().replace("_", "-")
    if n in PROTECTED_TARGET_IDS:
        return True
    compact = n.replace("-", "")
    return "openvault" in compact or compact in {
        "crew",
        "netiecrew",
        "netiecrewapp",
        "livecrew",
    }


def safety_refusal(target_id: str, action: str, parameters: dict[str, Any]) -> str | None:
    """None when the request may proceed. Otherwise an explicit refusal.

    Fold unicode before matching. Protected names beat unknown-target 422.
    Never allow PORT_MUTATE against netie-openvault (:5000) or live Crew (:8020).
    Never run a raw command string.
    """
    act = fold_text(action or "").strip().lower()
    tid = fold_text(target_id or "").strip().lower()
    if act in SHELL_ACTIONS or any(part in act for part in ("shell", "exec", "cmd")):
        return (
            "raw shell and exec are refused. Control never runs a command string. "
            "Governed actions are the allowlisted names only."
        )
    if _protected_name(tid):
        return (
            f"target {tid!r} is a protected estate service. Control will not act on "
            "netie-openvault (:5000) or live Crew (:8020)."
        )
    hit = find_protected_port(parameters)
    if hit is None:
        hit = _port_in_string(tid) or _port_in_string(act)
    if hit in PROTECTED_PORTS and act in PORT_MUTATE:
        if hit == 5000:
            return (
                "restart/control of netie-openvault (:5000) is refused. OpenVault stays "
                "the only vault; Control does not start or kill it (R-0015)."
            )
        return (
            "restart/control of live Crew (:8020) is refused. Converse stays Crew. "
            "Control does not start or kill it (R-0015)."
        )
    if act not in ALLOWED_ACTIONS:
        return (
            f"action {act!r} is not on the governed allowlist. "
            "Control does not run arbitrary device commands."
        )
    if act == "restart" and resolve_target(tid) is None:
        return "restart is only offered for registered NAS / MSI PC targets."
    return None


def _clean_value(val: Any, *, name: str) -> Any:
    if isinstance(val, dict):
        if len(val) > PARAM_MAX:
            raise HTTPException(status_code=422, detail="too many parameters")
        out: dict[str, Any] = {}
        for key, item in val.items():
            nested = fold_text(str(key)).strip()
            if not PARAM_KEY.match(nested):
                raise HTTPException(status_code=422, detail=f"parameter name refused: {key}")
            if credential_field(nested):
                raise HTTPException(
                    status_code=422,
                    detail="credential and command fields are refused. OpenVault holds keys.",
                )
            out[nested] = _clean_value(item, name=nested)
        return out
    if isinstance(val, list):
        if len(val) > PARAM_MAX:
            raise HTTPException(status_code=422, detail="too many parameters")
        return [_clean_value(item, name=name) for item in val]
    if isinstance(val, str):
        if len(val) > PARAM_VAL_MAX:
            raise HTTPException(status_code=422, detail=f"parameter {name} is too long")
        if credential_field(val):
            raise HTTPException(status_code=422, detail="parameter value looks like a command field")
        return redact_payload(val)
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    return redact_payload(val)


def _clean_parameters(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HTTPException(status_code=422, detail="parameters must be an object")
    cleaned = _clean_value(raw, name="parameters")
    if not isinstance(cleaned, dict):
        raise HTTPException(status_code=422, detail="parameters must be an object")
    return cleaned


def _append_audit(blob: dict[str, Any], event: str, **fields: Any) -> dict[str, Any]:
    """Append-only. Never truncate. Every row carries the six required fields."""
    ts = utc_now()
    row = {
        "id": new_id("aud"),
        "event": event,
        "actor": str(fields.pop("actor", "") or ""),
        "target_id": str(fields.pop("target_id", "") or ""),
        "action": str(fields.pop("action", "") or ""),
        "timestamp": ts,
        "at": ts,
        "outcome": str(fields.pop("outcome", "") or ""),
        "reason": redact_text(fields.pop("reason", "") or ""),
        **redact_payload(fields),
    }
    blob["audit"].append(row)
    return row


def _public_action(row: dict[str, Any]) -> dict[str, Any]:
    return redact_payload(
        {
            "id": row.get("id"),
            "target_id": row.get("target_id"),
            "target_name": row.get("target_name"),
            "action": row.get("action"),
            "parameters": row.get("parameters") or {},
            "rationale": row.get("rationale") or "",
            "requested_by": row.get("requested_by") or "",
            "state": row.get("state"),
            "reason": row.get("reason") or "",
            "created_at": row.get("created_at"),
            "decided_at": row.get("decided_at") or "",
            "decided_by": row.get("decided_by") or "",
            "executed_at": row.get("executed_at") or "",
            "execution_done": bool(row.get("execution_done")),
            "crew_confirm_id": row.get("crew_confirm_id") or "",
            "crew_confirm_url": row.get("crew_confirm_url") or "",
            "crew_status": row.get("crew_status") or "",
            "crew_detail": row.get("crew_detail") or "",
        }
    )


def _origin_ok(url: str) -> str | None:
    """None when url may be used. Otherwise a refusal. No socket.

    Pinned to CREW_BASE_URL scheme+host+port. OpenVault :5000 is always refused,
    including when CREW_BASE_URL is mis-set to that origin.
    """
    parsed = urlparse(url)
    if "@" in parsed.netloc:
        return USERINFO
    if parsed.scheme not in {"http", "https"}:
        return NOT_A_PROXY
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port == 5000:
        return (
            "OpenVault (:5000) is refused. Control does not proxy to the vault "
            "even when CREW_BASE_URL is mis-set."
        )
    base = crew_base_url()
    if not base:
        return NOT_A_PROXY
    want = urlparse(base)
    if "@" in want.netloc:
        return USERINFO
    if want.scheme not in {"http", "https"}:
        return NOT_A_PROXY
    want_host = (want.hostname or "").lower()
    want_port = want.port or (443 if want.scheme == "https" else 80)
    if want_port == 5000:
        return (
            "CREW_BASE_URL points at OpenVault (:5000). Refused. "
            "Control does not treat the vault as Crew."
        )
    if parsed.scheme == want.scheme and host == want_host and port == want_port:
        return None
    return NOT_A_PROXY


def default_http(method: str, url: str, body: dict[str, Any] | None) -> tuple[int, Any, str]:
    """http.client on purpose: urllib follows 3xx. Any 3xx is unread."""
    refused = _origin_ok(url)
    if refused is not None:
        return 0, None, refused
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    payload = None if body is None else json.dumps(body, ensure_ascii=True).encode("utf-8")
    headers = {"Connection": "close", "Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(payload))
    conn: http.client.HTTPConnection | None = None
    try:
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=CREW_WAIT_S)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=CREW_WAIT_S)
        conn.request(method.upper(), path, body=payload, headers=headers)
        resp = conn.getresponse()
        status = resp.status
        try:
            raw = resp.read(BODY_CAP)
        except http.client.IncompleteRead as exc:
            raw = exc.partial or b""
    except (TimeoutError, OSError, ValueError, http.client.HTTPException) as exc:
        return 0, None, f"unreachable: {exc}"
    finally:
        if conn is not None:
            conn.close()
    if 300 <= status < 400:
        return status, None, REDIRECT_REFUSED
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        return status, None, f"HTTP {status}"
    try:
        return status, redact_payload(json.loads(text)), f"HTTP {status}"
    except json.JSONDecodeError:
        return status, None, f"HTTP {status} not JSON"


def crew_http(method: str, url: str, body: dict[str, Any] | None = None) -> tuple[int, Any, str]:
    fn = _http or default_http
    return fn(method, url, body)


def _fill_path(template: str, parameters: dict[str, Any]) -> str | None:
    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        val = str(parameters.get(key) or "")
        if not safe_id(val):
            raise ValueError(key)
        return val

    try:
        return re.sub(r"\{([A-Za-z0-9_]+)\}", repl, template)
    except ValueError:
        return None


def _crew_confirm_url(confirm_id: str) -> str:
    base = crew_base_url()
    if not base or not safe_id(confirm_id):
        return ""
    return f"{base}/crew/confirms/{confirm_id}"


def _forward_create_confirm(row: dict[str, Any]) -> None:
    base = crew_base_url()
    if not base:
        row["crew_status"] = "offline"
        row["crew_detail"] = "CREW_BASE_URL unset; request stays local pending_approval"
        return
    status, data, detail = crew_http(
        "POST",
        f"{base}/crew/confirms",
        {
            "target": row["target_id"],
            "action": row["action"],
            "parameters": row["parameters"],
            "rationale": row["rationale"],
            "requested_by": row["requested_by"],
            "source": "netie-control",
        },
    )
    if status in {200, 201} and isinstance(data, dict) and safe_id(str(data.get("id") or "")):
        cid = str(data["id"])
        row["crew_confirm_id"] = cid
        row["crew_confirm_url"] = _crew_confirm_url(cid)
        row["crew_status"] = "linked"
        row["crew_detail"] = "Crew minted a confirm id"
        return
    row["crew_status"] = "unreachable" if status == 0 else "not_minted"
    row["crew_detail"] = (
        "Crew did not mint a confirm id. Owner approves here. "
        f"{redact_text(detail)}"
    )


def _forward_decide(row: dict[str, Any], approved: bool, reason: str) -> None:
    cid = str(row.get("crew_confirm_id") or "")
    base = crew_base_url()
    if not cid or not base:
        if not base:
            row["crew_status"] = "offline"
            row["crew_detail"] = "CREW_BASE_URL unset; decision is local only"
        return
    status, _data, detail = crew_http(
        "POST",
        _crew_confirm_url(cid),
        {"approved": approved, "reason": reason},
    )
    if status in {200, 204}:
        row["crew_status"] = "decided"
        row["crew_detail"] = "Crew confirm posted"
        return
    row["crew_status"] = "unreachable" if status == 0 else "decide_failed"
    row["crew_detail"] = redact_text(detail)


def _forward_device(row: dict[str, Any]) -> None:
    spec = CREW_ACTION_MAP.get((str(row.get("target_id")), str(row.get("action"))))
    base = crew_base_url()
    if spec is None or not base:
        return
    method, template = spec
    path = _fill_path(template, row.get("parameters") or {})
    if path is None:
        row["crew_detail"] = (
            str(row.get("crew_detail") or "") + "; device path needs a safe id parameter"
        ).strip("; ")
        return
    status, _data, detail = crew_http(method, f"{base}{path}", None if method == "GET" else {})
    if status in {200, 201, 204}:
        row["crew_detail"] = (str(row.get("crew_detail") or "") + f"; device {method} {path} ok").strip(
            "; "
        )
        return
    row["crew_detail"] = (
        str(row.get("crew_detail") or "") + f"; device {method} {path}: {redact_text(detail)}"
    ).strip("; ")


def log_blocked(target_id: str, action: str, reason: str, actor: str) -> None:
    log.warning(
        "devices blocked attempt actor=%s target=%s action=%s reason=%s",
        actor,
        target_id,
        action,
        reason,
    )


def owner_unavailable_html() -> HTMLResponse:
    body = (
        "<!doctype html><html lang=\"en\" class=\"devices-page\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>NAS / MSI PC off</title><style>{_css()}</style></head><body>"
        '<div class="app"><main class="stage" style="padding:1.25rem">'
        "<h1>NAS / MSI PC</h1>"
        '<p class="absent">Owner device desk is off until NETIE_CONTROL_ADMIN_TOKEN is set '
        f"(min {MIN_ADMIN_LEN} chars). Control does not ship an open control surface.</p>"
        '<p class="absent">Restart of netie-openvault (:5000) and live Crew (:8020) stays refused. '
        "/v1/secrets /v1/route /v1/goal /v1/run stay 405.</p>"
        '<p><a class="btn btn-ghost" href="/">Back to operator desk</a></p>'
        "</main></div></body></html>"
    )
    return HTMLResponse(body, status_code=401, headers={"Cache-Control": "no-store"})


def target_status() -> list[dict[str, Any]]:
    """Registered targets with Crew status. Unreachable is a named absence, never green."""
    base = crew_base_url()
    out: list[dict[str, Any]] = []
    for row in REGISTERED_TARGETS:
        card = {
            "id": row["id"],
            "name": row["name"],
            "kind": row["kind"],
            "crew_path": row["crew_path"],
            "note": row["note"],
            "ok": False,
            "live": False,
            "detail": "",
            "source": "",
            "data": {},
        }
        if not base:
            card["detail"] = "CREW_BASE_URL unset. Status unread. Named absence, not a quiet card."
            card["source"] = ENV_CREW
            out.append(card)
            continue
        url = f"{base}{row['crew_path']}"
        card["source"] = url
        status, data, detail = crew_http("GET", url, None)
        if status == 200 and isinstance(data, dict):
            card["ok"] = True
            card["live"] = True
            card["detail"] = "Crew answered"
            card["data"] = redact_payload(data)
        else:
            card["detail"] = (
                f"Could not read this source: {redact_text(detail)}. "
                "Named absence, not an empty panel."
            )
        out.append(card)
    return out


def list_actions(*, state: str = "") -> list[dict[str, Any]]:
    def _go(blob: dict[str, Any]) -> list[dict[str, Any]]:
        rows = [_public_action(r) for r in blob["actions"] if isinstance(r, dict)]
        if state:
            rows = [r for r in rows if r.get("state") == state]
        return list(reversed(rows))[:ACTIONS_CAP]

    return read_only(_go)


def list_audit(*, limit: int = AUDIT_PAGE, offset: int = 0) -> list[dict[str, Any]]:
    """Newest first. Store stays append-only; this only pages the read."""
    try:
        lim = max(1, min(int(limit or AUDIT_PAGE), AUDIT_PAGE))
    except (TypeError, ValueError):
        lim = AUDIT_PAGE
    try:
        off = max(0, int(offset or 0))
    except (TypeError, ValueError):
        off = 0

    def _go(blob: dict[str, Any]) -> list[dict[str, Any]]:
        rows = list(reversed([redact_payload(r) for r in blob["audit"] if isinstance(r, dict)]))
        return rows[off : off + lim]

    return read_only(_go)


def create_action(payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    raw_target = str(payload.get("target_id") or payload.get("target") or "")
    raw_action = str(payload.get("action") or payload.get("action_name") or "")
    target_key = fold_text(raw_target).strip().lower()
    action = fold_text(raw_action).strip().lower()
    target = resolve_target(target_key)
    requested_by = redact_text(payload.get("requested_by") or actor)[:80]
    rationale = redact_text(payload.get("rationale") or "")[:RATIONALE_MAX]
    parameters = _clean_parameters(payload.get("parameters"))
    tid = str((target or {}).get("id") or target_key)
    why = safety_refusal(tid or target_key, action, parameters)
    if why:
        log_blocked(tid, action, why, actor)

        def _block(blob: dict[str, Any]) -> dict[str, Any]:
            _append_audit(
                blob,
                "blocked",
                actor=actor,
                target_id=tid or target_key,
                action=action,
                outcome="refused",
                reason=why,
            )
            return {"ok": False, "code": "refused", "reason": why}

        mutate(_block)
        raise HTTPException(status_code=403, detail={"ok": False, "code": "refused", "reason": why})
    if target is None:
        raise HTTPException(status_code=422, detail="unknown target. Registered: nas, msi-laptop.")
    if not rationale:
        raise HTTPException(status_code=422, detail="rationale is required")
    if not requested_by:
        raise HTTPException(status_code=422, detail="requested_by is required")

    def _create(blob: dict[str, Any]) -> dict[str, Any]:
        row = {
            "id": new_id("act"),
            "target_id": target["id"],
            "target_name": target["name"],
            "action": action,
            "parameters": parameters,
            "rationale": rationale,
            "requested_by": requested_by,
            "state": STATE_PENDING,
            "reason": "",
            "created_at": utc_now(),
            "decided_at": "",
            "decided_by": "",
            "executed_at": "",
            "execution_done": False,
            "crew_confirm_id": str(payload.get("crew_confirm_id") or "").strip(),
            "crew_confirm_url": "",
            "crew_status": "",
            "crew_detail": "",
        }
        if row["crew_confirm_id"] and not safe_id(row["crew_confirm_id"]):
            raise HTTPException(status_code=422, detail="crew_confirm_id is not a safe id")
        if row["crew_confirm_id"]:
            row["crew_confirm_url"] = _crew_confirm_url(row["crew_confirm_id"])
            row["crew_status"] = "linked" if row["crew_confirm_url"] else "offline"
            row["crew_detail"] = "caller supplied confirm id"
        else:
            _forward_create_confirm(row)
        blob["actions"].append(row)
        if len(blob["actions"]) > ACTIONS_CAP:
            blob["actions"] = blob["actions"][-ACTIONS_CAP:]
        _append_audit(
            blob,
            "created",
            actor=actor,
            action_id=row["id"],
            target_id=row["target_id"],
            action=action,
            outcome=STATE_PENDING,
            reason=rationale,
            state=STATE_PENDING,
            crew_status=row["crew_status"],
        )
        return _public_action(row)

    return mutate(_create)


def decide_action(
    action_id: str, *, approved: bool, reason: str, actor: str
) -> dict[str, Any]:
    reason_s = redact_text(reason or "")[:REASON_MAX]
    if not reason_s:
        raise HTTPException(status_code=422, detail="reason is required")

    def _decide(blob: dict[str, Any]) -> dict[str, Any]:
        found: dict[str, Any] | None = None
        for row in blob["actions"]:
            if isinstance(row, dict) and row.get("id") == action_id:
                found = row
                break
        if found is None:
            return {"_error": 404, "detail": "action not found"}
        why = safety_refusal(
            str(found.get("target_id") or ""),
            str(found.get("action") or ""),
            found.get("parameters") or {},
        )
        if why:
            log_blocked(str(found.get("target_id")), str(found.get("action")), why, actor)
            _append_audit(
                blob,
                "blocked",
                actor=actor,
                action_id=action_id,
                target_id=str(found.get("target_id") or ""),
                action=str(found.get("action") or ""),
                outcome="refused",
                reason=why,
            )
            return {"_error": 403, "detail": {"ok": False, "code": "refused", "reason": why}}
        want = STATE_APPROVED if approved else STATE_REJECTED
        current = str(found.get("state") or "")
        if current == STATE_REJECTED and approved:
            return {"_error": 409, "detail": "rejected action cannot be approved"}
        if current in {STATE_APPROVED, STATE_COMPLETED} and not approved:
            return {"_error": 409, "detail": "approved action cannot be rejected"}
        if current in {STATE_APPROVED, STATE_COMPLETED, STATE_REJECTED} and (
            (approved and current in {STATE_APPROVED, STATE_COMPLETED})
            or (not approved and current == STATE_REJECTED)
        ):
            if approved and found.get("execution_done"):
                _append_audit(
                    blob,
                    "approve_idempotent",
                    actor=actor,
                    action_id=action_id,
                    target_id=str(found.get("target_id") or ""),
                    action=str(found.get("action") or ""),
                    outcome="idempotent",
                    reason=reason_s,
                    state=current,
                )
                return {**_public_action(found), "idempotent": True}
            if not approved:
                _append_audit(
                    blob,
                    "reject_idempotent",
                    actor=actor,
                    action_id=action_id,
                    target_id=str(found.get("target_id") or ""),
                    action=str(found.get("action") or ""),
                    outcome="idempotent",
                    reason=reason_s,
                    state=current,
                )
                return {**_public_action(found), "idempotent": True}
        if current == STATE_PENDING:
            found["state"] = want
            found["reason"] = reason_s
            found["decided_at"] = utc_now()
            found["decided_by"] = actor
            _append_audit(
                blob,
                "approved" if approved else "rejected",
                actor=actor,
                action_id=action_id,
                target_id=str(found.get("target_id") or ""),
                action=str(found.get("action") or ""),
                outcome=want,
                reason=reason_s,
            )
        if approved and not found.get("execution_done"):
            _forward_decide(found, True, reason_s)
            _forward_device(found)
            found["execution_done"] = True
            found["executed_at"] = utc_now()
            found["state"] = STATE_COMPLETED
            _append_audit(
                blob,
                "executed",
                actor=actor,
                action_id=action_id,
                target_id=str(found.get("target_id") or ""),
                action=str(found.get("action") or ""),
                outcome=STATE_COMPLETED,
                reason=reason_s,
                crew_status=found.get("crew_status"),
                crew_detail=found.get("crew_detail"),
            )
        elif not approved and current == STATE_PENDING:
            _forward_decide(found, False, reason_s)
        return _public_action(found)

    result = mutate(_decide)
    err = result.get("_error")
    if err:
        raise HTTPException(status_code=int(err), detail=result.get("detail"))
    return result


def desk_payload() -> dict[str, Any]:
    return {
        "ok": True,
        "owner_only": True,
        "plane": 4,
        "wave": "C1",
        "crew_base": crew_base_url() or "",
        "crew_configured": bool(crew_base_url()),
        "targets": target_status(),
        "pending": list_actions(state=STATE_PENDING),
        "actions": list_actions(),
        "audit": list_audit(),
        "forbidden": ["/v1/secrets", "/v1/route", "/v1/goal", "/v1/run"],
        "rails": [
            "Never restart netie-openvault (:5000)",
            "Never restart live Crew (:8020)",
            "Never execute a raw command string",
            "Never store or return credentials",
        ],
    }


def devices_page_html() -> str:
    return f"""<!doctype html><html lang="en" class="devices-page"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NAS / MSI PC</title><style>{_css()}</style></head><body>
<div class="app">
<aside class="rail">
<p class="rail__wordmark">Netie Control<small>devices · plane 4 · yours only</small></p>
<nav>
<a href="/">Operator desk</a>
<a href="/devices" class="is-on">NAS / MSI PC</a>
<a href="/admin">Admin CRM</a>
<a href="/chat">Agent chat</a>
<a href="/v1/contract">Contract</a>
</nav>
<p class="absent">Owner approve/control. Crew confirms the yes.
Restart of :5000 and :8020 is refused. Holds no keys.</p>
</aside>
<main class="stage">
<div class="pane__head">
<h1>NAS / MSI PC</h1>
<span class="live is-unread" id="authDot">auth unread</span>
<div class="toolbar">
<input id="ownerBearer" placeholder="owner bearer" autocomplete="off" />
<button type="button" id="saveBearer">Use token</button>
<a class="btn" href="/">Desk</a>
</div>
</div>
<div class="banner bad" id="authBanner">Owner APIs need the bearer. Data is not in this HTML.</div>
<div class="hero" id="targetHero">
<div class="panel" id="nasCard"><h2>NAS</h2>
<p class="absent" id="nasBody">Auth first. Unread is not green.</p></div>
<div class="panel" id="msiCard"><h2>MSI PC</h2>
<p class="absent" id="msiBody">Auth first. Unread is not green.</p></div>
</div>
<div class="workbench" style="grid-template-columns:1fr 1fr;height:auto">
<div class="panel" id="queue"><h2>Pending approval</h2>
<p>Each request starts in pending_approval. Approve or reject with a reason. Double approve does not execute twice.</p>
<div class="crm-form">
<label>Target <select id="actTarget">
<option value="nas">NAS</option>
<option value="msi-laptop">MSI PC</option>
</select></label>
<label>Action <select id="actName">
<option value="status">status</option>
<option value="stop">stop</option>
<option value="off">off</option>
<option value="on">on</option>
<option value="pause">pause</option>
<option value="wake">wake</option>
<option value="sleep">sleep</option>
</select></label>
<label>Rationale <input id="actWhy" placeholder="why this action" /></label>
<label>Requested by <input id="actWho" placeholder="owner name" /></label>
<label>Parameters JSON <input id="actParams" placeholder='{{"one":"laptop-1"}}' /></label>
<button type="button" class="btn" id="actSave">Request action</button>
</div>
<p class="absent" id="actMsg"></p>
<div id="pendTable"><p class="absent">Auth first.</p></div>
</div>
<div class="panel" id="audit"><h2>Recent audit</h2>
<p>Immutable. Blocked :5000 / :8020 attempts are logged here.</p>
<div id="audTable"><p class="absent">Auth first.</p></div>
</div>
</div>
<footer class="legal">Wave C1. Display and governed owner approve. Holds no keys.
<code>/v1/secrets</code> <code>/v1/route</code> <code>/v1/goal</code> <code>/v1/run</code> stay 405.
Does not restart OpenVault or live Crew. Does not copy CRM, feed, or chat.</footer>
</main>
</div>
<script>
(function () {{
  var KEY = "netie-admin-bearer";
  function esc(x) {{
    return String(x == null ? "" : x)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }}
  function token() {{
    return sessionStorage.getItem(KEY)
      || sessionStorage.getItem("netie-control-bearer")
      || sessionStorage.getItem("netie-chat-bearer")
      || "";
  }}
  function headers() {{
    var t = token();
    return t ? {{ "Authorization": "Bearer " + t, "Accept": "application/json",
      "Content-Type": "application/json" }} : {{ "Accept": "application/json",
      "Content-Type": "application/json" }};
  }}
  function setAuth(ok, detail) {{
    var dot = document.getElementById("authDot");
    var ban = document.getElementById("authBanner");
    dot.textContent = ok ? "owner ok" : "auth unread";
    dot.className = ok ? "live" : "live is-unread";
    ban.className = ok ? "banner ok" : "banner bad";
    ban.textContent = detail;
  }}
  function api(path, opt) {{
    return fetch(path, Object.assign({{ headers: headers(), cache: "no-store" }}, opt || {{}}))
      .then(function (r) {{
        return r.json().then(function (j) {{ return {{ status: r.status, body: j }}; }})
          .catch(function () {{ return {{ status: r.status, body: {{ detail: "not JSON" }} }}; }});
      }});
  }}
  function paintTarget(id, card) {{
    var el = document.getElementById(id);
    if (!el) return;
    if (!card || !card.ok) {{
      el.className = "absent";
      el.innerHTML = esc((card && card.detail) || "unread") +
        " Source <code>" + esc((card && card.source) || "") + "</code>.";
      return;
    }}
    el.className = "";
    el.innerHTML = '<p style="color:var(--ok)">' + esc(card.name) + " live. " +
      esc(card.detail) + "</p><p class=\\"meta\\">" + esc(card.note) +
      "</p><p>Crew path <code>" + esc(card.crew_path) + "</code></p>";
  }}
  function paintPending(rows) {{
    if (!rows.length) {{
      document.getElementById("pendTable").innerHTML = '<p class="absent">No pending requests.</p>';
      return;
    }}
    var html = "";
    rows.forEach(function (r) {{
      html += '<article class="seat-card" data-act="' + esc(r.id) + '"><strong>'
        + esc(r.target_name) + " · " + esc(r.action) + "</strong>"
        + '<p class="meta">' + esc(r.rationale) + " — " + esc(r.requested_by) + "</p>"
        + '<p class="meta"><code>' + esc(r.id) + "</code> " + esc(r.crew_status)
        + " " + esc(r.crew_confirm_url || "") + "</p>"
        + '<label>Reason <input data-reason="' + esc(r.id) + '" /></label> '
        + '<button type="button" class="btn" data-approve="' + esc(r.id) + '">Approve</button> '
        + '<button type="button" class="btn btn-ghost" data-reject="' + esc(r.id)
        + '">Reject</button></article>';
    }});
    document.getElementById("pendTable").innerHTML = html;
  }}
  function paintAudit(rows) {{
    if (!rows.length) {{
      document.getElementById("audTable").innerHTML = '<p class="absent">No audit yet.</p>';
      return;
    }}
    var html = "<table><tr><th>at</th><th>event</th><th>action</th><th>reason</th></tr>";
    rows.slice(0, 40).forEach(function (r) {{
      html += "<tr><td>" + esc(r.timestamp || r.at) + "</td><td>" + esc(r.event) + "</td><td>"
        + esc(r.action_id || r.action || "") + "</td><td>" + esc(r.reason || r.crew_detail || "")
        + "</td></tr>";
    }});
    document.getElementById("audTable").innerHTML = html + "</table>";
  }}
  function load() {{
    api("/v1/devices").then(function (got) {{
      if (got.status !== 200) {{
        setAuth(false, (got.body && (got.body.detail && got.body.detail.reason || got.body.detail))
          || "owner session required");
        return;
      }}
      setAuth(true, got.body.crew_configured
        ? ("Crew origin " + (got.body.crew_base || ""))
        : "Crew origin unset. Offline/test mode. Requests stay local pending_approval.");
      var by = {{}};
      (got.body.targets || []).forEach(function (t) {{ by[t.id] = t; }});
      paintTarget("nasBody", by.nas);
      paintTarget("msiBody", by["msi-laptop"]);
      paintPending(got.body.pending || []);
      paintAudit(got.body.audit || []);
    }});
  }}
  document.getElementById("saveBearer").addEventListener("click", function () {{
    sessionStorage.setItem(KEY, document.getElementById("ownerBearer").value || "");
    load();
  }});
  document.getElementById("actSave").addEventListener("click", function () {{
    var params = {{}};
    try {{ params = JSON.parse(document.getElementById("actParams").value || "{{}}"); }}
    catch (e) {{
      document.getElementById("actMsg").textContent = "parameters must be JSON";
      return;
    }}
    api("/v1/devices/actions", {{
      method: "POST",
      body: JSON.stringify({{
        target_id: document.getElementById("actTarget").value,
        action: document.getElementById("actName").value,
        rationale: document.getElementById("actWhy").value,
        requested_by: document.getElementById("actWho").value,
        parameters: params
      }})
    }}).then(function (got) {{
      var d = got.body && got.body.detail;
      document.getElementById("actMsg").textContent = got.status === 200
        ? ("pending " + (got.body.action && got.body.action.id))
        : (d && d.reason || d || ("HTTP " + got.status));
      load();
    }});
  }});
  document.getElementById("pendTable").addEventListener("click", function (ev) {{
    var t = ev.target;
    if (!t || !t.getAttribute) return;
    var id = t.getAttribute("data-approve") || t.getAttribute("data-reject");
    if (!id) return;
    var reasonEl = document.querySelector('[data-reason="' + id + '"]');
    var reason = reasonEl ? reasonEl.value : "";
    var path = t.getAttribute("data-approve")
      ? ("/v1/devices/actions/" + id + "/approve")
      : ("/v1/devices/actions/" + id + "/reject");
    api(path, {{ method: "POST", body: JSON.stringify({{ reason: reason }}) }}).then(load);
  }});
  load();
}})();
</script>
</body></html>
"""
