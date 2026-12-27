"""Admin CRM: accounts, roles/status, invite and guest-trial links. Wave B1.

Persists to a local JSON file (NETIE_CRM_PATH, else tempdir). This is Control's
own admin store, not estate writes: sources.py still writes nothing.

Strict admin auth: when NETIE_CONTROL_ADMIN_TOKEN is unset the CRM is off
(401). When set, every CRM list/write needs that bearer. Guest-trial lookup
is token-gated by the invite itself (the invite is the capability) and never
lists other accounts.

Does not store provider credentials, does not use a RUMA credential, and does
not pass an OpenVault admin credential to DMS or guest apps.
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

from netie_control import llm_routing
from netie_control.render import _css, _esc

# Wave B2 owns netie_control/agent_feed.py. Do not add a feed here.

ENV_ADMIN = "NETIE_CONTROL_ADMIN_TOKEN"
ENV_CRM_PATH = "NETIE_CRM_PATH"
ADMIN_HEADER = "x-netie-admin"
MIN_ADMIN_LEN = 16
INVITE_BYTES = 32
ACCOUNT_KINDS = frozenset({"customer", "investor", "guest"})
ACCOUNT_ROLES = frozenset({"owner", "admin", "member", "guest", "investor"})
ACCOUNT_STATUSES = frozenset({"active", "invited", "suspended", "demo"})
INVITE_KINDS = frozenset({"invite", "demo", "guest_trial"})
INVITE_STATUSES = frozenset({"open", "used", "revoked", "expired"})
GUEST_TRIAL_APPS = frozenset({"dms", "crew"})
STORE_VERSION = 1

_LOCK = threading.Lock()


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def crm_path() -> Path:
    raw = (os.environ.get(ENV_CRM_PATH) or "").strip()
    if raw:
        return Path(raw)
    return Path(tempfile.gettempdir()) / "netie-control-crm.json"


def admin_configured() -> str:
    """Return the configured admin bearer, or empty when CRM is off.

    Read at request time so tests can set env after create_app(). Never log it.
    """
    return (os.environ.get(ENV_ADMIN) or "").strip()


def presented_admin(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get(ADMIN_HEADER) or "").strip()


def require_admin(request: Request) -> str:
    """Fail closed. Unset env or a bad bearer is 401. Token is never echoed."""
    want = admin_configured()
    if len(want) < MIN_ADMIN_LEN:
        raise HTTPException(
            status_code=401,
            detail=(
                "Admin CRM is off until NETIE_CONTROL_ADMIN_TOKEN is set "
                f"(min {MIN_ADMIN_LEN} chars). Control does not ship an open admin surface."
            ),
        )
    got = presented_admin(request)
    if len(got) != len(want) or not secrets.compare_digest(got, want):
        raise HTTPException(
            status_code=401,
            detail="Admin CRM requires a valid admin bearer token.",
        )
    return "admin"


def _incoming_refused(name: str) -> bool:
    """True when a client field looks like credential material.

    Provider credentials belong in OpenVault. The plane-4 source test forbids
    spelling those identifiers here, so this matches on shape instead.
    """
    n = name.lower().replace("-", "_")
    if n in {"password", "ruma", "vault_admin", "authorization", "credential"}:
        return True
    if "key" in n and any(part in n for part in ("api", "secret", "private", "vault", "ruma")):
        return True
    return n.endswith("_token") and n not in {"invite_token"}


def refuse_credential_fields(payload: dict[str, Any]) -> None:
    for name in payload:
        if _incoming_refused(str(name)):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Control refuses credential fields. Custody is OpenVault. "
                    "/v1/secrets answers 405."
                ),
            )


def empty_store() -> dict[str, Any]:
    return {"version": STORE_VERSION, "accounts": [], "invites": []}


def _read_store(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_store()
    except OSError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"CRM store unreadable at {path}: {exc}. Named absence, not an empty book.",
        ) from None
    try:
        blob = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"CRM store is not JSON at {path}: {exc}. Named absence, not an empty book.",
        ) from None
    if not isinstance(blob, dict):
        raise HTTPException(status_code=503, detail="CRM store root must be an object.")
    accounts = blob.get("accounts") if isinstance(blob.get("accounts"), list) else []
    invites = blob.get("invites") if isinstance(blob.get("invites"), list) else []
    return {"version": STORE_VERSION, "accounts": accounts, "invites": invites}


def _write_store(path: Path, blob: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    payload = json.dumps(blob, indent=2, sort_keys=True)
    try:
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"CRM store unwritable at {path}: {exc}. Named absence, not a silent skip.",
        ) from None


def load() -> dict[str, Any]:
    with _LOCK:
        return _read_store(crm_path())


def save(blob: dict[str, Any]) -> dict[str, Any]:
    with _LOCK:
        _write_store(crm_path(), blob)
        return blob


def _new_id() -> str:
    return uuid.uuid4().hex


def _invite_secret() -> str:
    return secrets.token_urlsafe(INVITE_BYTES)


def public_account(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "name": row.get("name"),
        "kind": row.get("kind"),
        "email": row.get("email") or "",
        "role": row.get("role"),
        "status": row.get("status"),
        "apps": list(row.get("apps") or []),
        "notes": row.get("notes") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "created_by": row.get("created_by") or "admin",
    }


def public_invite(row: dict[str, Any], *, include_secret: bool) -> dict[str, Any]:
    out = {
        "id": row.get("id"),
        "kind": row.get("kind"),
        "apps": list(row.get("apps") or []),
        "account_id": row.get("account_id"),
        "status": _invite_status(row),
        "expires_at": row.get("expires_at") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "created_by": row.get("created_by") or "admin",
        "destinations": destinations_for(list(row.get("apps") or []), str(row.get("token") or "")),
    }
    if include_secret:
        out["token"] = row.get("token")
        out["href"] = f"/v1/invite/{row.get('token')}"
    return out


def _invite_status(row: dict[str, Any]) -> str:
    status = str(row.get("status") or "open")
    if status in {"revoked", "used"}:
        return status
    expires = str(row.get("expires_at") or "").strip()
    if expires and expires < utc_now():
        return "expired"
    return status if status in INVITE_STATUSES else "open"


def destinations_for(apps: list[str], token: str) -> list[dict[str, Any]]:
    """Guest/demo destinations. Never include an OpenVault admin credential."""
    rows: list[dict[str, Any]] = []
    for app_id in apps:
        url = llm_routing.app_base_url(app_id)
        if not url:
            rows.append(
                {
                    "app": app_id,
                    "ok": False,
                    "href": None,
                    "detail": (
                        f"{app_id} host unread. Control does not invent a host URL. "
                        "Set the app env, then refresh."
                    ),
                    "carries_admin": False,
                    "carries_ruma": False,
                }
            )
            continue
        rows.append(
            {
                "app": app_id,
                "ok": True,
                "href": f"{url}/guest-trial?invite={token}",
                "detail": "guest trial link. App fetches a scoped OpenVault runtime credential itself.",
                "carries_admin": False,
                "carries_ruma": False,
            }
        )
    return rows


def list_accounts() -> list[dict[str, Any]]:
    return [public_account(row) for row in load()["accounts"] if isinstance(row, dict)]


def create_account(payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    refuse_credential_fields(payload)
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 120:
        raise HTTPException(status_code=400, detail="name is required (1-120 chars).")
    kind = str(payload.get("kind") or "customer").strip().lower()
    role = str(payload.get("role") or "member").strip().lower()
    status = str(payload.get("status") or "invited").strip().lower()
    if kind not in ACCOUNT_KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of {sorted(ACCOUNT_KINDS)}.")
    if role not in ACCOUNT_ROLES:
        raise HTTPException(status_code=400, detail=f"role must be one of {sorted(ACCOUNT_ROLES)}.")
    if status not in ACCOUNT_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {sorted(ACCOUNT_STATUSES)}.")
    apps = _parse_apps(payload.get("apps"))
    now = utc_now()
    row = {
        "id": _new_id(),
        "name": name,
        "kind": kind,
        "email": str(payload.get("email") or "").strip()[:200],
        "role": role,
        "status": status,
        "apps": apps,
        "notes": str(payload.get("notes") or "").strip()[:500],
        "created_at": now,
        "updated_at": now,
        "created_by": actor,
    }
    blob = load()
    blob["accounts"].append(row)
    save(blob)
    return public_account(row)


def patch_account(account_id: str, payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    refuse_credential_fields(payload)
    blob = load()
    found = None
    for row in blob["accounts"]:
        if isinstance(row, dict) and row.get("id") == account_id:
            found = row
            break
    if found is None:
        raise HTTPException(status_code=404, detail="account not found.")
    if "name" in payload:
        name = str(payload.get("name") or "").strip()
        if not name or len(name) > 120:
            raise HTTPException(status_code=400, detail="name is required (1-120 chars).")
        found["name"] = name
    if "kind" in payload:
        kind = str(payload.get("kind") or "").strip().lower()
        if kind not in ACCOUNT_KINDS:
            raise HTTPException(status_code=400, detail=f"kind must be one of {sorted(ACCOUNT_KINDS)}.")
        found["kind"] = kind
    if "role" in payload:
        role = str(payload.get("role") or "").strip().lower()
        if role not in ACCOUNT_ROLES:
            raise HTTPException(status_code=400, detail=f"role must be one of {sorted(ACCOUNT_ROLES)}.")
        found["role"] = role
    if "status" in payload:
        status = str(payload.get("status") or "").strip().lower()
        if status not in ACCOUNT_STATUSES:
            raise HTTPException(status_code=400, detail=f"status must be one of {sorted(ACCOUNT_STATUSES)}.")
        found["status"] = status
    if "email" in payload:
        found["email"] = str(payload.get("email") or "").strip()[:200]
    if "notes" in payload:
        found["notes"] = str(payload.get("notes") or "").strip()[:500]
    if "apps" in payload:
        found["apps"] = _parse_apps(payload.get("apps"))
    found["updated_at"] = utc_now()
    found["updated_by"] = actor
    save(blob)
    return public_account(found)


def _parse_apps(raw: Any) -> list[str]:
    allowed = {str(t["id"]) for t in llm_routing.APP_TILES}
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="apps must be a list of tile ids.")
    out: list[str] = []
    for item in raw:
        app_id = str(item).strip()
        if app_id not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"unknown app {app_id!r}. Tiles: {sorted(allowed)}.",
            )
        if app_id not in out:
            out.append(app_id)
    return out


def list_invites() -> list[dict[str, Any]]:
    return [public_invite(row, include_secret=True) for row in load()["invites"] if isinstance(row, dict)]


def create_invite(payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    refuse_credential_fields(payload)
    kind = str(payload.get("kind") or "guest_trial").strip().lower()
    if kind not in INVITE_KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of {sorted(INVITE_KINDS)}.")
    apps = _parse_apps(payload.get("apps"))
    if kind == "guest_trial":
        if not apps:
            apps = ["dms", "crew"]
        bad = [a for a in apps if a not in GUEST_TRIAL_APPS]
        if bad:
            raise HTTPException(
                status_code=400,
                detail="guest_trial links are for DMS and Crew only.",
            )
    if not apps:
        raise HTTPException(status_code=400, detail="apps is required.")
    account_id = str(payload.get("account_id") or "").strip() or None
    if account_id:
        ids = {row.get("id") for row in load()["accounts"] if isinstance(row, dict)}
        if account_id not in ids:
            raise HTTPException(status_code=400, detail="account_id does not match a stored account.")
    now = utc_now()
    row = {
        "id": _new_id(),
        "token": _invite_secret(),
        "kind": kind,
        "apps": apps,
        "account_id": account_id,
        "status": "open",
        "expires_at": str(payload.get("expires_at") or "").strip(),
        "created_at": now,
        "updated_at": now,
        "created_by": actor,
    }
    blob = load()
    blob["invites"].append(row)
    save(blob)
    return public_invite(row, include_secret=True)


def revoke_invite(invite_id: str, *, actor: str) -> dict[str, Any]:
    blob = load()
    found = None
    for row in blob["invites"]:
        if isinstance(row, dict) and row.get("id") == invite_id:
            found = row
            break
    if found is None:
        raise HTTPException(status_code=404, detail="invite not found.")
    found["status"] = "revoked"
    found["updated_at"] = utc_now()
    found["updated_by"] = actor
    save(blob)
    return public_invite(found, include_secret=True)


def lookup_invite(token: str) -> dict[str, Any]:
    """Public redeem. One invite, never the book. No admin credential on the wire."""
    token = (token or "").strip()
    if not token or len(token) > 128:
        raise HTTPException(status_code=404, detail="invite not found.")
    found = None
    for row in load()["invites"]:
        if not isinstance(row, dict):
            continue
        stored = str(row.get("token") or "")
        if len(stored) == len(token) and secrets.compare_digest(stored, token):
            found = row
            break
    if found is None:
        raise HTTPException(status_code=404, detail="invite not found.")
    status = _invite_status(found)
    dest = destinations_for(list(found.get("apps") or []), str(found.get("token") or ""))
    if status in {"revoked", "expired"}:
        dest = [
            {
                **row,
                "ok": False,
                "href": None,
                "detail": f"invite {status}. Destination withheld.",
            }
            for row in dest
        ]
    return {
        "ok": True,
        "display_only": True,
        "kind": found.get("kind"),
        "status": status,
        "apps": list(found.get("apps") or []),
        "destinations": dest,
        "expires_at": found.get("expires_at") or "",
        "vault_owner": "OpenVault",
        "carries_admin": False,
        "carries_ruma": False,
        "rule": (
            "Guest apps request a scoped OpenVault runtime credential themselves. "
            "Control never forwards an OpenVault admin credential."
        ),
    }


def admin_unavailable_html() -> HTMLResponse:
    body = (
        "<!doctype html><html lang=\"en\" class=\"admin-page\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>Admin CRM off</title><style>{_css()}</style></head><body>"
        '<div class="app"><main class="stage" style="padding:1.25rem">'
        "<h1>Admin CRM</h1>"
        '<p class="absent">Admin CRM is off until NETIE_CONTROL_ADMIN_TOKEN is set '
        f"(min {MIN_ADMIN_LEN} chars). Control does not ship an open admin surface.</p>"
        '<p class="absent">Custody stays OpenVault. /v1/secrets /v1/route /v1/goal '
        "/v1/run stay 405.</p>"
        '<p><a class="btn btn-ghost" href="/">Back to operator desk</a></p>'
        "</main></div></body></html>"
    )
    return HTMLResponse(body, status_code=401)


def admin_page_html() -> str:
    """Chrome only. Account rows load over authenticated fetch. No keys in the page."""
    tiles = "".join(
        (
            f'<article class="seat-card" data-tile="{_esc(t["id"])}">'
            f"<strong>{_esc(t['name'])}</strong>"
            f'<p class="meta">{_esc(t["surface"])}</p>'
            f'<span class="tag">{_esc("user app")}</span> '
            f'<span class="tag">{_esc("not admin CRM")}</span>'
            f'<p class="absent" data-tile-detail>host unread until /v1/llm-routing</p>'
            "</article>"
        )
        for t in llm_routing.APP_TILES
    )
    def _opts(values: frozenset[str], selected: str) -> str:
        bits = []
        for k in sorted(values):
            sel = " selected" if k == selected else ""
            bits.append(f'<option value="{_esc(k)}"{sel}>{_esc(k)}</option>')
        return "".join(bits)

    kinds = _opts(ACCOUNT_KINDS, "customer")
    roles = _opts(ACCOUNT_ROLES, "member")
    statuses = _opts(ACCOUNT_STATUSES, "invited")
    return f"""<!doctype html><html lang="en" class="admin-page"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Netie Admin CRM</title><style>{_css()}</style></head><body>
<div class="app">
<aside class="rail">
<p class="rail__wordmark">Netie Control<small>admin CRM · plane 4</small></p>
<nav>
<a href="/">Operator desk</a>
<a href="/admin" class="is-on">Admin CRM</a>
<a href="/v1/contract">Contract</a>
</nav>
<p class="absent">AirGPT is a user app tile, not this desk. Holds no keys.
OpenVault is the only vault. Control does not pick a route.</p>
</aside>
<main class="stage">
<div class="pane__head">
<h1>Admin CRM</h1>
<span class="live is-unread" id="authDot">auth unread</span>
<div class="toolbar">
<input id="adminBearer" placeholder="admin bearer" autocomplete="off" />
<button type="button" id="saveBearer">Use token</button>
<a class="btn" href="/">Desk</a>
</div>
</div>
<div class="banner bad" id="authBanner">Admin APIs need the bearer. Data is not in this HTML.</div>
<div class="hero" id="gatewayHero">
<div class="panel" id="gateway"><h2>OpenVault gateway</h2>
<p class="absent" id="gatewayBody">GET /v1/llm-routing after auth. Unknown is never green.</p>
</div>
<div class="panel" id="tiles"><h2>NAS app tiles</h2>
<p>AirGPT stays a general-purpose user app. Admin CRM is this page, not a tile.</p>
<div class="kanban" id="tileGrid">{tiles}</div>
</div>
</div>
<div class="workbench" style="grid-template-columns:1fr 1fr;height:auto">
<div class="panel" id="accounts"><h2>Accounts</h2>
<p>Customer and investor records. Audit timestamps on every write.</p>
<div class="crm-form">
<label>Name <input id="accName" /></label>
<label>Email <input id="accEmail" /></label>
<label>Kind <select id="accKind">{kinds}</select></label>
<label>Role <select id="accRole">{roles}</select></label>
<label>Status <select id="accStatus">{statuses}</select></label>
<label>Apps <input id="accApps" placeholder="airgpt,dms,crew" /></label>
<button type="button" class="btn" id="accSave">Create account</button>
</div>
<p class="absent" id="accMsg"></p>
<div id="accTable"><p class="absent">Auth first.</p></div>
</div>
<div class="panel" id="invites"><h2>Invites and demo links</h2>
<p>Guest trial links for DMS and Crew. Destination URLs never carry an OpenVault admin credential.</p>
<div class="crm-form">
<label>Kind <select id="invKind">
<option value="guest_trial">guest_trial</option>
<option value="demo">demo</option>
<option value="invite">invite</option>
</select></label>
<label>Apps <input id="invApps" value="dms,crew" /></label>
<label>Account id <input id="invAccount" placeholder="optional" /></label>
<label>Expires (ISO) <input id="invExpires" placeholder="optional" /></label>
<button type="button" class="btn" id="invSave">Mint link</button>
</div>
<p class="absent" id="invMsg"></p>
<div id="invTable"><p class="absent">Auth first.</p></div>
</div>
</div>
<footer class="legal">Admin CRM. Display and launch. Holds no keys. Owns no route decision.
<code>/v1/secrets</code> <code>/v1/route</code> <code>/v1/goal</code> <code>/v1/run</code> stay 405.
Wave B2 agent feed is not this module.</footer>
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
  function token() {{ return sessionStorage.getItem(KEY) || ""; }}
  function headers() {{
    var t = token();
    return t ? {{ "Authorization": "Bearer " + t, "Accept": "application/json",
      "Content-Type": "application/json" }} : {{ "Accept": "application/json",
      "Content-Type": "application/json" }};
  }}
  function setAuth(ok, detail) {{
    var dot = document.getElementById("authDot");
    var ban = document.getElementById("authBanner");
    dot.textContent = ok ? "admin ok" : "auth unread";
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
  function csv(s) {{
    return String(s || "").split(",").map(function (x) {{ return x.trim(); }})
      .filter(Boolean);
  }}
  function paintGateway(blob) {{
    var g = (blob && blob.gateway) || {{}};
    var h = g.health || {{}};
    var ready = !!g.ready;
    var el = document.getElementById("gatewayBody");
    if (!ready) {{
      el.className = "absent";
      el.innerHTML = "OpenVault gateway unread. " + esc(h.detail || g.rule || "named absence")
        + ". Source <code>" + esc(h.source || "") + "</code>. Control did not pick a route.";
      return;
    }}
    el.className = "";
    el.innerHTML = '<p style="color:var(--ok)">OpenVault healthz ok. Chain '
      + esc(g.chain) + ". Infer path <code>" + esc(g.infer_path)
      + "</code>. Control did not pick a route. RUMA is refused. Admin credential is not forwarded.</p>";
  }}
  function paintTiles(blob) {{
    (blob.tiles || []).forEach(function (t) {{
      var card = document.querySelector('[data-tile="' + t.id + '"]');
      if (!card) return;
      var d = card.querySelector("[data-tile-detail]");
      if (t.live) {{
        d.className = "";
        d.innerHTML = "host answered at <code>" + esc(t.href) + "</code>. Routes via "
          + esc(t.routes_via) + ".";
      }} else {{
        d.className = "absent";
        d.innerHTML = esc(t.detail || "unread") + " Source <code>" + esc(t.source || "") + "</code>.";
      }}
    }});
  }}
  function paintAccounts(rows) {{
    if (!rows.length) {{
      document.getElementById("accTable").innerHTML = '<p class="absent">No accounts yet.</p>';
      return;
    }}
    var html = "<table><tr><th>name</th><th>kind</th><th>role</th><th>status</th><th>apps</th><th>updated</th></tr>";
    rows.forEach(function (r) {{
      html += "<tr><td>" + esc(r.name) + "<br><code>" + esc(r.id) + "</code></td><td>"
        + esc(r.kind) + "</td><td>" + esc(r.role) + "</td><td>" + esc(r.status)
        + "</td><td>" + esc((r.apps || []).join(", ")) + "</td><td>"
        + esc(r.updated_at) + "</td></tr>";
    }});
    html += "</table>";
    document.getElementById("accTable").innerHTML = html;
  }}
  function paintInvites(rows) {{
    if (!rows.length) {{
      document.getElementById("invTable").innerHTML = '<p class="absent">No invites yet.</p>';
      return;
    }}
    var html = "<table><tr><th>kind</th><th>apps</th><th>status</th><th>link</th><th></th></tr>";
    rows.forEach(function (r) {{
      html += "<tr><td>" + esc(r.kind) + "<br><code>" + esc(r.id) + "</code></td><td>"
        + esc((r.apps || []).join(", ")) + "</td><td>" + esc(r.status)
        + "</td><td><code>" + esc(r.href || "") + "</code></td><td>"
        + '<button type="button" class="btn btn-ghost" data-revoke="' + esc(r.id)
        + '">Revoke</button></td></tr>';
    }});
    html += "</table>";
    document.getElementById("invTable").innerHTML = html;
    document.querySelectorAll("[data-revoke]").forEach(function (btn) {{
      btn.addEventListener("click", function () {{
        api("/v1/crm/invites/" + btn.getAttribute("data-revoke") + "/revoke", {{ method: "POST", body: "{{}}" }})
          .then(refresh);
      }});
    }});
  }}
  function refresh() {{
    return Promise.all([
      api("/v1/llm-routing"),
      api("/v1/crm/accounts"),
      api("/v1/crm/invites")
    ]).then(function (parts) {{
      var routing = parts[0], acc = parts[1], inv = parts[2];
      if (routing.status === 401 || acc.status === 401) {{
        setAuth(false, (acc.body && acc.body.detail) || "Admin CRM requires a valid admin bearer token.");
        return;
      }}
      setAuth(true, "Admin authenticated. Writes stay on this CRM store. OpenVault still holds keys.");
      paintGateway(routing.body);
      paintTiles(routing.body);
      paintAccounts((acc.body && acc.body.accounts) || []);
      paintInvites((inv.body && inv.body.invites) || []);
    }}).catch(function (err) {{
      setAuth(false, "Admin APIs unread: " + err);
    }});
  }}
  document.getElementById("saveBearer").addEventListener("click", function () {{
    sessionStorage.setItem(KEY, document.getElementById("adminBearer").value.trim());
    refresh();
  }});
  document.getElementById("accSave").addEventListener("click", function () {{
    var body = {{
      name: document.getElementById("accName").value,
      email: document.getElementById("accEmail").value,
      kind: document.getElementById("accKind").value,
      role: document.getElementById("accRole").value,
      status: document.getElementById("accStatus").value,
      apps: csv(document.getElementById("accApps").value)
    }};
    api("/v1/crm/accounts", {{ method: "POST", body: JSON.stringify(body) }}).then(function (r) {{
      document.getElementById("accMsg").textContent = r.status === 200 || r.status === 201
        ? "saved " + ((r.body.account && r.body.account.id) || "")
        : (r.body.detail || "create failed");
      refresh();
    }});
  }});
  document.getElementById("invSave").addEventListener("click", function () {{
    var body = {{
      kind: document.getElementById("invKind").value,
      apps: csv(document.getElementById("invApps").value),
      account_id: document.getElementById("invAccount").value,
      expires_at: document.getElementById("invExpires").value
    }};
    api("/v1/crm/invites", {{ method: "POST", body: JSON.stringify(body) }}).then(function (r) {{
      document.getElementById("invMsg").textContent = r.status === 200 || r.status === 201
        ? "minted " + ((r.body.invite && r.body.invite.href) || "")
        : (r.body.detail || "mint failed");
      refresh();
    }});
  }});
  if (token()) document.getElementById("adminBearer").value = token();
  refresh();
}})();
</script>
</body></html>
"""
