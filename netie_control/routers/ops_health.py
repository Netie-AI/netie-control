"""Owner-only ops: LLM policy/spend-cap + NAS health. Wave C2.

Mounted by app.create_app. Same AccessGuard as the rest of Control when the
guard is on. Same admin bearer as CRM (`crm.require_admin`). Does not touch
crm.py, llm_routing.py, agent_feed*, agent_chat*, or Wave C1 approve.
"""

from __future__ import annotations

import html
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from netie_control import crm, llm_policy, nas_health
from netie_control.render import _css, _esc

router = APIRouter()


def _err(exc: llm_policy.PolicyError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={
            "ok": False,
            "code": exc.code,
            "message": exc.message,
            "owner": llm_policy.INFERENCE_OWNER,
        },
        headers={"Cache-Control": "no-store"},
    )


def _ruma() -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "ok": False,
            "code": "ruma_forbidden",
            "message": "RUMA profile is off-limits. OpenVault will not bind it.",
            "owner": llm_policy.INFERENCE_OWNER,
        },
        headers={"Cache-Control": "no-store"},
    )


def _ok(content: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(content, status_code=status, headers={"Cache-Control": "no-store"})


def _ssrf() -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "ok": False,
            "code": "ssrf",
            "message": nas_health.NOT_A_PROXY,
            "owner": "Netie Control",
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/ops/llm-policies")
def llm_policies_list(request: Request) -> JSONResponse:
    crm.require_admin(request)
    return _ok(llm_policy.list_policies())


@router.get("/api/ops/llm-policies/{app_id}")
def llm_policies_get(app_id: str, request: Request) -> JSONResponse:
    crm.require_admin(request)
    try:
        llm_policy.assert_not_ruma(app_id, where="app")
        pol = llm_policy.get_policy(app_id)
    except llm_policy.RumaForbidden:
        return _ruma()
    except llm_policy.PolicyError as exc:
        return _err(exc)
    return _ok({"ok": True, "policy": pol.to_dict()})


@router.put("/api/ops/llm-policies/{app_id}")
def llm_policies_put(app_id: str, request: Request, payload: dict[str, Any]) -> JSONResponse:
    crm.require_admin(request)
    try:
        llm_policy.assert_not_ruma(app_id, where="app")
        pol = llm_policy.put_policy(app_id, payload or {})
    except llm_policy.RumaForbidden:
        return _ruma()
    except llm_policy.PolicyError as exc:
        return _err(exc)
    return _ok({"ok": True, "policy": pol.to_dict()})


@router.post("/api/ops/llm-probe")
def llm_probe(request: Request, payload: dict[str, Any]) -> JSONResponse:
    """Lightweight OpenVault routing test. Returns provider/model/latency/status. No secrets."""
    crm.require_admin(request)
    try:
        blob = llm_policy.run_probe(payload or {})
    except llm_policy.RumaForbidden:
        return _ruma()
    except llm_policy.PolicyError as exc:
        return _err(exc)
    return _ok(blob)


@router.get("/api/ops/nas-health")
def nas_health_get(
    request: Request,
    target: str = Query("", max_length=40),
    url: str = Query("", max_length=200),
    host: str = Query("", max_length=120),
) -> JSONResponse:
    crm.require_admin(request)
    if (url or "").strip() or (host or "").strip():
        return _ssrf()
    tid = (target or "").strip()
    if tid and "://" in tid:
        return _ssrf()
    if tid and nas_health.target_by_id(tid) is None:
        return _ssrf()
    return _ok(nas_health.collect(target_id=tid))


def _write_refused(path: str) -> JSONResponse:
    return JSONResponse(
        status_code=405,
        content={
            "code": "not_this_plane",
            "message": (
                "NAS health is GET only. Control never restarts or mutates "
                "OpenVault :5000 or Crew :8020."
            ),
            "owner": "Netie Control",
            "path": path,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.api_route(
    "/api/ops/nas-health",
    methods=["POST", "PUT", "PATCH", "DELETE"],
    include_in_schema=False,
)
def nas_health_write_refused() -> JSONResponse:
    return _write_refused("/api/ops/nas-health")


@router.api_route(
    "/api/ops/nas-restart",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    include_in_schema=False,
)
def nas_restart_absent() -> JSONResponse:
    """There is no restart surface. 404 names the decision so it cannot silently appear."""
    return JSONResponse(
        status_code=404,
        content={
            "ok": False,
            "code": "no_restart",
            "message": (
                "Control does not restart NAS apps, OpenVault :5000, or Crew :8020."
            ),
            "owner": "Netie Control",
        },
        headers={"Cache-Control": "no-store"},
    )


def _state_class(state: str) -> str:
    if state == "healthy":
        return "ok"
    if state == "degraded":
        return "warn"
    return "bad"


def render_ops_health_html(policies: dict[str, Any], nas: dict[str, Any]) -> str:
    """Server-rendered owner page. No forms. No Jinja. Same chrome as the desk."""
    pol_rows = []
    for pol in policies.get("policies") or []:
        pol_rows.append(
            "<tr>"
            f"<td>{_esc(pol.get('app'))}</td>"
            f"<td>{_esc(pol.get('primary'))}</td>"
            f"<td>{_esc(pol.get('fallback'))}</td>"
            f"<td>{_esc(pol.get('daily_spend_cap_usd'))}</td>"
            f"<td>{_esc(pol.get('session_spend_cap_usd'))}</td>"
            f"<td>{_esc(pol.get('notes'))}</td>"
            "</tr>"
        )
    nas_rows = []
    for row in nas.get("targets") or []:
        state = str(row.get("state") or "down")
        nas_rows.append(
            "<tr>"
            f"<td>{_esc(row.get('label'))}</td>"
            f"<td><code>{_esc(row.get('url'))}</code></td>"
            f"<td>{_esc(row.get('http_status'))}</td>"
            f"<td>{_esc(row.get('latency_ms'))}</td>"
            f'<td><span class="pill {_state_class(state)}">{_esc(state)}</span></td>'
            f"<td>{_esc(row.get('detail'))}</td>"
            "</tr>"
        )
    agg = str(nas.get("aggregate") or "down")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ops health</title><style>{_css()}</style></head><body>
<div class="app"><main class="stage" style="padding:1.25rem">
<p class="rail__wordmark">Netie Control<small>Wave C2 · owner only</small></p>
<h1>Ops health</h1>
<p>OpenVault is the sole vault and the sole runtime router. Control displays
policy and spend caps. <code>/v1/route</code> stays 405. RUMA is off-limits.</p>
<p class="absent">NAS health is GET only. Control never restarts OpenVault
<code>:5000</code> or Crew <code>:8020</code>.</p>
<div class="panel" id="llm-policies">
<h2>LLM routing policies</h2>
<p>dms / crew / crew-preview default Claude-first. guest-trial is Gemini-first
with a strict daily and session cap.</p>
<table>
<tr><th>app</th><th>primary</th><th>fallback</th><th>daily cap</th>
<th>session cap</th><th>notes</th></tr>
{"".join(pol_rows) or "<tr><td colspan=6 class=absent>unread</td></tr>"}
</table>
</div>
<div class="panel" id="nas-health">
<h2>NAS app health <span class="pill {_state_class(agg)}">{html.escape(agg)}</span></h2>
<table>
<tr><th>app</th><th>url</th><th>HTTP</th><th>ms</th><th>state</th><th>detail</th></tr>
{"".join(nas_rows) or "<tr><td colspan=6 class=absent>unread</td></tr>"}
</table>
</div>
<p><a class="btn btn-ghost" href="/">Back to operator desk</a>
<a class="btn btn-ghost" href="/admin">Admin CRM</a></p>
</main></div></body></html>"""


@router.get("/ops/health", response_class=HTMLResponse)
def ops_health_page(request: Request) -> HTMLResponse:
    if len(crm.admin_configured()) < crm.MIN_ADMIN_LEN:
        body = (
            "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>Ops health off</title><style>{_css()}</style></head><body>"
            '<div class="app"><main class="stage" style="padding:1.25rem">'
            "<h1>Ops health</h1>"
            '<p class="absent">Owner ops is off until NETIE_CONTROL_ADMIN_TOKEN is set '
            f"(min {crm.MIN_ADMIN_LEN} chars). Control does not ship an open admin surface.</p>"
            '<p><a class="btn btn-ghost" href="/">Back to operator desk</a></p>'
            "</main></div></body></html>"
        )
        return HTMLResponse(body, status_code=401, headers={"Cache-Control": "no-store"})
    policies = llm_policy.list_policies()
    nas = nas_health.collect()
    return HTMLResponse(
        render_ops_health_html(policies, nas),
        headers={"Cache-Control": "no-store"},
    )
