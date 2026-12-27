"""Owner NAS / MSI PC HTTP. Wave C1.

Mounted by app.create_app. Same AccessGuard as the rest of Control when the
guard is on. Every /v1/devices* route needs the owner bearer
(NETIE_CONTROL_ADMIN_TOKEN). Fail closed when it is unset.

Does not import or call CRM, agent feed, or agent chat.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from netie_control import devices

router = APIRouter()


def _ok(content: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(content, status_code=status, headers={"Cache-Control": "no-store"})


@router.get("/devices", response_class=HTMLResponse)
def devices_page() -> HTMLResponse:
    if len(devices.admin_configured()) < devices.MIN_ADMIN_LEN:
        return devices.owner_unavailable_html()
    return HTMLResponse(devices.devices_page_html(), headers={"Cache-Control": "no-store"})


@router.get("/v1/devices")
def v1_devices(request: Request) -> JSONResponse:
    devices.require_owner(request)
    return _ok(devices.desk_payload())


@router.get("/v1/devices/actions")
def v1_devices_actions(
    request: Request,
    state: str = Query("", max_length=40),
) -> JSONResponse:
    devices.require_owner(request)
    return _ok({"ok": True, "actions": devices.list_actions(state=state)})


@router.post("/v1/devices/actions")
def v1_devices_actions_create(request: Request, payload: dict[str, Any]) -> JSONResponse:
    actor = devices.require_owner(request)
    row = devices.create_action(payload or {}, actor=actor)
    return _ok({"ok": True, "action": row})


@router.post("/v1/devices/actions/{action_id}/approve")
def v1_devices_approve(
    action_id: str, request: Request, payload: dict[str, Any]
) -> JSONResponse:
    actor = devices.require_owner(request)
    row = devices.decide_action(
        action_id,
        approved=True,
        reason=str((payload or {}).get("reason") or ""),
        actor=actor,
    )
    return _ok({"ok": True, "action": row, "idempotent": bool(row.get("idempotent"))})


@router.post("/v1/devices/actions/{action_id}/reject")
def v1_devices_reject(
    action_id: str, request: Request, payload: dict[str, Any]
) -> JSONResponse:
    actor = devices.require_owner(request)
    row = devices.decide_action(
        action_id,
        approved=False,
        reason=str((payload or {}).get("reason") or ""),
        actor=actor,
    )
    return _ok({"ok": True, "action": row, "idempotent": bool(row.get("idempotent"))})


@router.get("/v1/devices/audit")
def v1_devices_audit(
    request: Request,
    limit: int = Query(devices.AUDIT_PAGE, ge=1, le=devices.AUDIT_PAGE),
    offset: int = Query(0, ge=0),
) -> JSONResponse:
    devices.require_owner(request)
    return _ok({"ok": True, "audit": devices.list_audit(limit=limit, offset=offset)})
