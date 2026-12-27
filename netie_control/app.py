"""Netie Control - the operator shell. Plane 4.

What this is, per NETIE.md section 3: the estate shell operators use. First page is
Cortex internals; second ring is route and budget status, the repo/epic/ticket board,
and local CLI launchers.

What it is NOT, and the reason those refusals are routes rather than omissions: an
engine, a key vault, a route picker, or a third orchestrator. It holds no keys and owns
no route decision.

A capability that is merely absent gets added back by the next person who needs it and
does not know why it was left out. So the three forbidden ones answer **405 with the
reason and the owner**, and a test asserts each. That turns "we decided not to" into
something the codebase enforces.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.datastructures import MutableHeaders

from netie_control import (
    access_guard,
    agent_chat_routes,
    agent_feed_routes,
    crm,
    devices_routes,
    imprint,
    llm_routing,
    read_auth,
    sources,
)
from netie_control.render import render_page
from netie_control.routers import ops_health

CONSTRUCTOR_SKIN_NAMES = frozenset({"index.html", "app.js", "styles.css", "engine.js", "README.md"})

_CONSTRUCTOR_UNREAD_HTML = (
    "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<title>Constructor unread</title>"
    "<style>.absent{color:#c99a6a;font-style:italic}</style></head><body>"
    '<p class="absent">Constructor skin unread. This shell launches the sketch. '
    "Live run stays Cortex "
    '<a href="http://127.0.0.1:8010/cortex/constructor/">'
    "http://127.0.0.1:8010/cortex/constructor/</a>. "
    "Control is not the engine. POST /v1/run stays 405.</p>"
    "</body></html>"
)


def constructor_skin_dir() -> Path:
    env = (os.environ.get("NETIE_CONSTRUCTOR_DIR") or "").strip()
    if env:
        return Path(env)
    for candidate in (Path(r"E:\Constructor"), Path(r"D:\Constructor")):
        if (candidate / "index.html").is_file():
            return candidate
    return Path(r"E:\Constructor")


def _constructor_unread() -> HTMLResponse:
    """Missing skin is a stated absence, not FastAPI JSON that looks like a crash."""
    return HTMLResponse(_CONSTRUCTOR_UNREAD_HTML, status_code=503)


def _constructor_file(name: str) -> Path | None:
    if name not in CONSTRUCTOR_SKIN_NAMES:
        raise HTTPException(status_code=404, detail="not found")
    path = constructor_skin_dir() / name
    if not path.is_file():
        return None
    return path

router = APIRouter()

#: Each entry is a capability the constitution assigns to another plane, the owner it
#: belongs to, and the clause. Answering 405 rather than 404 is deliberate: 404 says
#: "no such thing", which invites someone to build it. 405 says "this exists as a
#: decision, and the decision was no".
FORBIDDEN: dict[str, dict[str, str]] = {
    "/v1/secrets": {
        "owner": "OpenVault",
        "why": "Control holds no keys. There is exactly one key vault in this company "
               "(NETIE.md section 3). A local secret store here would be the second one.",
    },
    "/v1/route": {
        "owner": "OpenVault FreeRoute",
        "why": "Control owns no route decision. It may display which route was chosen "
               "and what it cost; choosing is plane 2.",
    },
    "/v1/goal": {
        "owner": "Cortex",
        "why": "Goal alignment decides the shape of work, which is plane 3. A second "
               "place that decides work shape is a third orchestrator (NETIE.md section 6).",
    },
    "/v1/run": {
        "owner": "Cortex",
        "why": "No write reaches a customer system except through a Cortex action type. "
               "Control may launch a LOCAL CLI lane; it may not execute against a customer.",
    },
}


def _forbidden_response(path: str) -> JSONResponse:
    spec = FORBIDDEN[path]
    return JSONResponse(
        status_code=405,
        content={
            "code": "not_this_plane",
            "message": spec["why"],
            "owner": spec["owner"],
            "path": path,
        },
    )


@router.get("/healthz")
def healthz() -> dict[str, Any]:
    return {"status": "ok", "product": "netie-control", "plane": 4, "build": imprint.read()}


@router.get("/favicon.ico")
def favicon() -> Response:
    """Browsers probe this. 204 is a stated empty, not a 404 that looks like a missing app."""
    return Response(status_code=204)


def _reading(fn: Any) -> dict[str, Any]:
    return fn().to_dict()


def state(*, include_gate: bool = True, include_board: bool = True, include_pads: bool = True) -> dict[str, Any]:
    """Desk payload. Gate, gh board, and Claude pads are optional so GET / can paint first.

    Talk, health, and belt share the pool so a hung /crew/health cannot stack
    a second wait after /crew/wakes.
    """
    jobs = {
        "crew_talk": sources.crew_talk_view,
        "cortex": sources.cortex_view,
        "openvault": sources.openvault_view,
        "spaceship": sources.spaceship_host_view,
        "crew": sources.crew_belt_view,
        "crew_health": sources.crew_health_view,
        "kb": sources.kb_view,
        "runtime": sources.runtime_view,
        "fleet": sources.fleet_view,
        "you": sources.you_desk,
        "surfaces": sources.desktop_surfaces_view,
        "claims": sources.claims_board,
        "sidecar": sources.sidecar_view,
    }
    if include_board:
        jobs["board"] = sources.board
    if include_gate:
        jobs["gate"] = sources.estate_gate
    if include_pads:
        jobs["claude_pads"] = sources.claude_pads_view
    out: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=max(len(jobs), 1)) as pool:
        futs = {key: pool.submit(_reading, fn) for key, fn in jobs.items()}
        for key, fut in futs.items():
            out[key] = fut.result()
    if not include_gate:
        out["gate"] = sources.Reading.unreachable(
            "GET /v1/gate",
            "deferred so the desk paints first",
        ).to_dict()
    if not include_board:
        out["board"] = sources.Reading.unreachable(
            "GET /v1/board",
            "deferred so the desk paints first",
        ).to_dict()
    if not include_pads:
        out["claude_pads"] = sources.Reading.unreachable(
            "GET /v1/pads",
            "deferred so the desk paints first",
        ).to_dict()
    out["plans"] = sources.Reading.unreachable(
        "GET /v1/plans",
        "deferred so the desk paints first",
    ).to_dict()
    out["prompts"] = sources.Reading.unreachable(
        "GET /v1/prompts",
        "deferred so the desk paints first",
    ).to_dict()
    out["fetch"] = sources.Reading.unreachable(
        "GET /v1/fetch",
        "deferred so the desk paints first",
    ).to_dict()
    out["pickup"] = sources.pickup_from_readings(out["fleet"], out["board"]).to_dict()
    out["crew_converse"] = sources.crew_base()
    out["contract"] = sources.agent_contract()
    out["build"] = imprint.read()
    out["coordinate"] = sources.coordinate_from_readings(out).to_dict()
    out["launchers"] = [
        {
            "name": launcher.name,
            "blurb": launcher.blurb,
            "cwd": launcher.cwd,
            "argv": list(launcher.argv),
            "executes": False,
        }
        for launcher in sources.LAUNCHERS
    ]
    return out


@router.get("/v1/state")
def v1_state() -> dict[str, Any]:
    """Desk JSON without the estate gate or gh board. Those are GET /v1/gate and GET /v1/board."""
    blob = state(include_gate=False, include_board=False, include_pads=False)
    blob["display_only"] = True
    return blob


@router.get("/v1/gate")
def v1_gate() -> dict[str, Any]:
    """Live estate gate. Display only. Slow on purpose; the desk does not wait."""
    reading = sources.estate_gate()
    return {
        "ok": reading.ok,
        "display_only": True,
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
        "age_s": reading.age_s,
    }


@router.get("/v1/board")
def v1_board() -> dict[str, Any]:
    """GitHub Issues / PRs / Actions. Display only. Hung gh is named unread, not a 60s wait."""
    reading = sources.board()
    return {
        "ok": reading.ok,
        "display_only": True,
        "assign_owner": "GitHub Issues + CLAIMS.json",
        "poll_s": sources.OPS_POLL_S,
        "poll": "/v1/ops",
        "ttl_s": sources.BOARD_TTL_S,
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
        "age_s": reading.age_s,
    }


@router.get("/v1/ops")
def v1_ops() -> dict[str, Any]:
    """Live ops poll: board + CLAIMS fleet + pickup. Display only. Does not assign."""
    reading = sources.ops_view()
    return {
        "ok": bool(reading.ok),
        "display_only": True,
        "assign_owner": "GitHub Issues + CLAIMS.json",
        "run_owner": "Cortex",
        "poll_s": sources.OPS_POLL_S,
        "poll": "/v1/ops",
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
        "age_s": reading.age_s,
    }


@router.get("/v1/belt")
def v1_belt() -> dict[str, Any]:
    """Proxy Crew GET /v1/belt. Display only. Control does not hand off."""
    reading = sources.crew_belt_view()
    return {
        "ok": reading.ok,
        "display_only": True,
        "converse_owner": "Netie Crew",
        "converse_url": sources.crew_base(),
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
    }


@router.get("/v1/fleet")
def v1_fleet() -> dict[str, Any]:
    """CLAIMS seats plus lane guess. Display only. Control does not seat."""
    reading = sources.fleet_view()
    return {
        "ok": reading.ok,
        "display_only": True,
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
        "age_s": reading.age_s,
    }


@router.get("/v1/pads")
def v1_pads() -> dict[str, Any]:
    """Live Claude pads on this PC. Display only. Does not start Claude (R-0015)."""
    reading = sources.claude_pads_view()
    return {
        "ok": reading.ok,
        "display_only": True,
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
        "age_s": reading.age_s,
    }


@router.get("/constructor", include_in_schema=False)
def constructor_redirect() -> RedirectResponse:
    return RedirectResponse(url="/constructor/", status_code=307)


@router.get("/constructor/", response_model=None)
def constructor_index() -> FileResponse | HTMLResponse:
    """Launch Constructor sketch. Chat compiles locally. Live run stays Cortex :8010."""
    path = _constructor_file("index.html")
    if path is None:
        return _constructor_unread()
    return FileResponse(path)


@router.get("/constructor/{name}", response_model=None)
def constructor_asset(name: str) -> FileResponse | HTMLResponse:
    path = _constructor_file(name)
    if path is None:
        return _constructor_unread()
    return FileResponse(path)


@router.get("/v1/pickup")
def v1_pickup() -> dict[str, Any]:
    """CLAIMS unseated tray. Board only if gh is quick. Display only. Does not assign."""
    reading = sources.pickup_view()
    return {
        "ok": bool(reading.ok),
        "display_only": True,
        "assign_owner": "GitHub Issues + CLAIMS.json",
        "run_owner": "Cortex",
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
        "age_s": reading.age_s,
    }


@router.get("/v1/you")
def v1_you() -> dict[str, Any]:
    """Numbered human steps. Display only. Control does not execute them."""
    reading = sources.you_desk()
    return {
        "ok": reading.ok,
        "display_only": True,
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
    }


@router.get("/v1/contract")
def v1_contract() -> dict[str, Any]:
    """Seating protocol for every lane. Display only. Control does not assign."""
    return sources.agent_contract()


@router.get("/v1/skills")
def v1_skills(q: str = Query("", max_length=120), limit: int = Query(8, ge=1, le=20)) -> dict[str, Any]:
    """Proxy Netie-KB search. Display only. Control does not run a skill."""
    if not (q or "").strip():
        return {
            "ok": False,
            "display_only": True,
            "owner": "Netie-KB",
            "source": sources.kb_base() + "/search",
            "detail": "empty query",
            "data": {},
        }
    reading = sources.kb_search(q, limit=limit)
    return {
        "ok": reading.ok,
        "display_only": True,
        "owner": "Netie-KB",
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
    }


@router.get("/v1/skill/{sid}")
def v1_skill(sid: str) -> dict[str, Any]:
    """One registry artifact, truncated. Display only. Control does not run it."""
    reading = sources.kb_show(sid)
    return {
        "ok": reading.ok,
        "display_only": True,
        "owner": "Netie-KB",
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
    }


@router.get("/v1/coordinate")
def v1_coordinate() -> dict[str, Any]:
    """Grok-class invoke map. Display only. Control does not invoke or spawn."""
    reading = sources.coordinate_view()
    return {
        "ok": reading.ok,
        "display_only": True,
        "run_owner": "Cortex",
        "assign_owner": "GitHub Issues + CLAIMS.json",
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
        "age_s": reading.age_s,
    }


def _display_get(reading: sources.Reading, **extra: Any) -> dict[str, Any]:
    blob: dict[str, Any] = {
        "ok": reading.ok,
        "display_only": True,
        "source": reading.source,
        "detail": reading.detail,
        "data": reading.data,
    }
    blob.update(extra)
    return blob


@router.get("/v1/sidecar")
def v1_sidecar() -> dict[str, Any]:
    """Sidecar :8023 health. Display only. Control does not start or bind it."""
    return _display_get(
        sources.sidecar_view(),
        owner="Crew sidecar :8023",
        run_owner="Cortex",
    )


@router.get("/v1/plans")
def v1_plans() -> dict[str, Any]:
    """Sidecar GET /v1/plans. Display only. Control does not run a plan."""
    return _display_get(
        sources.sidecar_plans_view(),
        owner="Crew sidecar :8023",
        run_owner="Cortex",
    )


@router.get("/v1/prompts")
def v1_prompts() -> dict[str, Any]:
    """Sidecar GET /v1/prompts. Ids/titles only. Bodies refuse. Display only."""
    return _display_get(
        sources.sidecar_prompts_view(),
        owner="Crew sidecar :8023",
        run_owner="Cortex",
    )


@router.get("/v1/fetch")
def v1_fetch(q: str = Query("", max_length=120)) -> dict[str, Any]:
    """Sidecar GET /v1/fetch. Loopback only. Not an open proxy. Display only."""
    return _display_get(
        sources.sidecar_fetch_view(q),
        owner="Crew sidecar :8023",
        run_owner="Cortex",
    )


@router.get("/v1/launchers")
def v1_launchers() -> dict[str, Any]:
    """Declared local CLI lanes. Display only. P-CTL-2 does not execute them."""
    return _display_get(
        sources.launchers_view(),
        owner="Netie Control",
        run_owner="Cortex",
        parked="P-CTL-2",
    )


@router.get("/admin", response_class=HTMLResponse)
def admin_index() -> HTMLResponse:
    """Admin CRM chrome. Off (401) until NETIE_CONTROL_ADMIN_TOKEN is set."""
    if len(crm.admin_configured()) < crm.MIN_ADMIN_LEN:
        return crm.admin_unavailable_html()
    return HTMLResponse(crm.admin_page_html())


@router.get("/v1/llm-routing")
def v1_llm_routing(request: Request) -> dict[str, Any]:
    """OpenVault gateway readiness + app tiles. Display only. Does not pick a route."""
    crm.require_admin(request)
    return llm_routing.routing_status()


@router.get("/v1/crm/accounts")
def v1_crm_accounts(request: Request) -> dict[str, Any]:
    crm.require_admin(request)
    return {"ok": True, "accounts": crm.list_accounts()}


@router.post("/v1/crm/accounts")
def v1_crm_accounts_create(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    actor = crm.require_admin(request)
    account = crm.create_account(payload, actor=actor)
    return {"ok": True, "account": account}


@router.patch("/v1/crm/accounts/{account_id}")
def v1_crm_accounts_patch(
    request: Request, account_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    actor = crm.require_admin(request)
    account = crm.patch_account(account_id, payload, actor=actor)
    return {"ok": True, "account": account}


@router.get("/v1/crm/invites")
def v1_crm_invites(request: Request) -> dict[str, Any]:
    crm.require_admin(request)
    return {"ok": True, "invites": crm.list_invites()}


@router.post("/v1/crm/invites")
def v1_crm_invites_create(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    actor = crm.require_admin(request)
    invite = crm.create_invite(payload, actor=actor)
    return {"ok": True, "invite": invite}


@router.post("/v1/crm/invites/{invite_id}/revoke")
def v1_crm_invites_revoke(request: Request, invite_id: str) -> dict[str, Any]:
    actor = crm.require_admin(request)
    invite = crm.revoke_invite(invite_id, actor=actor)
    return {"ok": True, "invite": invite}


@router.get("/v1/invite/{token}")
def v1_invite_lookup(token: str) -> dict[str, Any]:
    """Guest/demo redeem. One invite. Never the CRM book. Never an admin credential."""
    return crm.lookup_invite(token)


@router.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(render_page(state(include_gate=False, include_board=False, include_pads=False)))


def create_app() -> FastAPI:
    # Read first so a half-configured guard refuses before anything is built (no half-on).
    access = access_guard.config_from_env()
    app = FastAPI(
        title="Netie Control",
        description="Operator shell. Displays and launches. Holds no keys, decides no route.",
        version="0.1.0",
    )
    app.include_router(router)
    app.include_router(agent_feed_routes.router)
    app.include_router(agent_chat_routes.router)
    app.include_router(devices_routes.router)
    app.include_router(ops_health.router)

    for path in FORBIDDEN:
        def _make(p: str):
            def _handler() -> JSONResponse:
                return _forbidden_response(p)
            return _handler

        # Registered for every verb so the refusal is the answer regardless of how it
        # is reached. A GET that 404s while a POST 405s reads as an oversight.
        app.add_api_route(
            path, _make(path),
            methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            include_in_schema=True,
        )

    app.add_middleware(_NoStore)
    # GET / is ~72 KB of HTML and every tab polls JSON; compress anything over 1 KB.
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    # ReadAuth is inner relative to AccessGuard. When Access is off it is the outer
    # check: direct loopback stays open; everything else needs a bearer.
    app.add_middleware(read_auth.ReadAuth)
    if access is not None:
        # Added last, so it is outermost: a denied request reaches no handler. Off means
        # not installed at all, so responses stay byte-identical to the unguarded app.
        host, aud = access
        app.add_middleware(access_guard.AccessGuard, host=host, aud=aud)
    return app


class _NoStore:
    """Cache-Control: no-store on /, /admin, /chat, /devices, /ops/health, /v1/*, /api/*.

    This page's truth must not be served stale by a browser or proxy. The only cache
    allowed is sources.shared_read, which states its age (Reading.age_s). Pure ASGI on
    purpose: BaseHTTPMiddleware re-streams the body, which makes GZip compress even
    responses under its minimum_size.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if (
            path not in {"/", "/admin", "/chat", "/devices", "/ops/health"}
            and not path.startswith("/v1/")
            and not path.startswith("/api/")
        ):
            await self.app(scope, receive, send)
            return

        async def _send(message: Any) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, _send)


app = create_app()
