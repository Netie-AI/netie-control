"""Read-only LLM routing status and NAS app-tile discovery. Wave B1.

Control displays which OpenVault gateway path apps use. It does not choose a
route (/v1/route stays 405), does not hold provider credentials (/v1/secrets
stays 405), and does not mint or forward an OpenVault admin credential to DMS
or guest apps.

Live probes reuse sources.loopback_get_json / loopback_get_status so the
existing allowlist and SSRF refusals stay the only network path.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

from netie_control import sources

# Wave B2 owns netie_control/agent_feed.py. This module must not grow a feed.

GATEWAY_CHAIN = "OpenVault -> Gemini shim / Claude API / Claude shim"
INFERENCE_OWNER = "OpenVault"
#: Unprivileged inference path apps call. Control never posts to it.
GATEWAY_INFER_PATH = "/v1/infer"
GATEWAY_HEALTH_PATH = "/api/healthz"
GATEWAY_SHIMS_PATH = "/api/providers/free"
DOC_PATH = "docs/SHARED_LLM_ROUTING.md"

#: User-facing NAS app tiles. AirGPT is a general-purpose user app, not Admin CRM.
#: Admin CRM lives at Control /admin (this shell), not as a tile here.
APP_TILES: tuple[dict[str, Any], ...] = (
    {
        "id": "airgpt",
        "name": "AirGPT",
        "kind": "user_app",
        "surface": "general-purpose user app",
        "admin_crm": False,
        "env_url": "NETIE_AIRGPT_URL",
        "guest_trial": False,
        "llm": True,
    },
    {
        "id": "dms",
        "name": "DMS",
        "kind": "user_app",
        "surface": "document workspace",
        "admin_crm": False,
        "env_url": "NETIE_DMS_URL",
        "guest_trial": True,
        "llm": True,
    },
    {
        "id": "crew",
        "name": "Crew",
        "kind": "user_app",
        "surface": "converse",
        "admin_crm": False,
        "env_url": "NETIE_CREW_URL",
        "guest_trial": True,
        "llm": True,
    },
    {
        "id": "ad-studio",
        "name": "Space video",
        "kind": "user_app",
        "surface": "ad-studio / Space video editor",
        "admin_crm": False,
        "env_url": "NETIE_AD_STUDIO_URL",
        "guest_trial": False,
        "llm": True,
    },
    {
        "id": "owner-console",
        "name": "Owner Console",
        "kind": "user_app",
        "surface": "owner console",
        "admin_crm": False,
        "env_url": "NETIE_OWNER_CONSOLE_URL",
        "guest_trial": False,
        "llm": True,
    },
)

CUSTODY = {
    "vault_owner": "OpenVault",
    "control_holds_credentials": False,
    "control_chooses_route": False,
    "ruma_allowed": False,
    "openvault_admin_to_dms": False,
    "openvault_admin_to_guest_apps": False,
    "guest_and_apps_receive": "scoped runtime or gateway credentials from OpenVault, never an admin credential",
    "per_app_provider_setup": False,
    "chain": GATEWAY_CHAIN,
    "infer_path": GATEWAY_INFER_PATH,
    "doc": DOC_PATH,
    "refusals": ["/v1/secrets", "/v1/route", "/v1/goal", "/v1/run"],
}


def _env_url(name: str) -> str:
    return (os.environ.get(name) or "").strip().rstrip("/")


def app_base_url(app_id: str) -> str:
    """Configured launch URL for one tile. Crew already has a loopback default.

    DMS, AirGPT, ad-studio, and Owner Console have no default here: inventing a
    host URL is HUMAN_STOP. Unset renders as a named absence, never green.
    """
    if app_id == "crew":
        return sources.crew_base()
    for tile in APP_TILES:
        if tile["id"] == app_id:
            return _env_url(str(tile["env_url"]))
    return ""


def slim_gateway_blob(payload: Any) -> dict[str, Any]:
    """Keep liveness fields only. Drop anything that could name a holder or credential."""
    if not isinstance(payload, dict):
        return {}
    keep = {}
    for key in ("status", "service", "product", "ok", "plane"):
        if key in payload:
            keep[key] = payload[key]
    return keep


def _probe_gateway() -> dict[str, Any]:
    """OpenVault health + optional shim catalog. Display only. Does not infer."""
    base = sources.openvault_base()
    health_url = f"{base}{GATEWAY_HEALTH_PATH}"
    shims_url = f"{base}{GATEWAY_SHIMS_PATH}"
    # Never follow 3xx: a loopback 302 to another host/port is SSRF.
    get_json = partial(sources.loopback_get_json, follow_redirects=False)
    with ThreadPoolExecutor(max_workers=2) as pool:
        health_f = pool.submit(get_json, health_url, sources.OPENVAULT_USAGE_WAIT_S)
        shims_f = pool.submit(get_json, shims_url, sources.OPENVAULT_USAGE_WAIT_S)
        health = health_f.result()
        shims = shims_f.result()
    health_ok = bool(health.ok) and (health.data or {}).get("status") == "ok"
    # Unknown never green: a quiet miss is unread, not ready.
    ready = health_ok
    shims_ok = bool(shims.ok)
    return {
        "owner": INFERENCE_OWNER,
        "chain": GATEWAY_CHAIN,
        "infer_path": GATEWAY_INFER_PATH,
        "infer_url": f"{base}{GATEWAY_INFER_PATH}",
        "base": base,
        "ready": ready,
        "unread": not ready,
        "health": {
            "ok": health.ok,
            "live": health_ok,
            "source": health.source,
            "detail": health.detail or ("healthz ok" if health_ok else "OpenVault healthz unread"),
            "data": slim_gateway_blob(health.data) if health.ok else None,
        },
        "shims": {
            "ok": shims_ok,
            "source": shims.source,
            "detail": shims.detail or ("shim catalog ok" if shims_ok else "shim catalog unread"),
            "names": _shim_names(shims.data) if shims_ok else [],
        },
        "chooses_route": False,
        "rule": (
            "Apps call the unprivileged OpenVault inference route. Control never "
            "stores provider credentials, never uses a RUMA credential, and never "
            "passes an OpenVault admin credential to DMS or guest apps."
        ),
    }


def _shim_names(payload: Any) -> list[str]:
    """Ids/labels only. No credential material."""
    if not isinstance(payload, dict):
        return []
    rows = payload.get("providers") or payload.get("items") or payload.get("shims") or []
    if isinstance(payload.get("free"), list):
        rows = payload.get("free") or rows
    names: list[str] = []
    if isinstance(rows, list):
        for row in rows[:12]:
            if isinstance(row, str) and row.strip():
                names.append(row.strip()[:80])
            elif isinstance(row, dict):
                label = row.get("id") or row.get("name") or row.get("label") or row.get("provider")
                if label:
                    names.append(str(label)[:80])
    return names


def _probe_tile(tile: dict[str, Any]) -> dict[str, Any]:
    app_id = str(tile["id"])
    env_name = str(tile["env_url"])
    url = app_base_url(app_id)
    out = {
        "id": app_id,
        "name": tile["name"],
        "kind": tile["kind"],
        "surface": tile["surface"],
        "admin_crm": False,
        "guest_trial": bool(tile["guest_trial"]),
        "llm": bool(tile["llm"]),
        "env_url": env_name,
        "href": url or None,
        "live": False,
        "unread": True,
        "detail": "",
        "source": url or env_name,
        "routes_via": GATEWAY_CHAIN,
    }
    if not url:
        out["detail"] = (
            f"{env_name} unset. Control does not invent a host URL (HT1/HT2 HUMAN_STOP)."
        )
        return out
    reading = sources.loopback_get_status(url, timeout=sources.OPENVAULT_USAGE_WAIT_S)
    out["source"] = reading.source or url
    out["detail"] = reading.detail or ("host answered" if reading.ok else "host unread")
    out["live"] = bool(reading.ok)
    out["unread"] = not bool(reading.ok)
    return out


def routing_status() -> dict[str, Any]:
    """Gateway readiness plus configured app tiles. Display only. Never green on unknown."""
    gateway = _probe_gateway()
    with ThreadPoolExecutor(max_workers=max(len(APP_TILES), 1)) as pool:
        futs = [pool.submit(_probe_tile, tile) for tile in APP_TILES]
        tiles = [fut.result() for fut in futs]
    live_n = sum(1 for t in tiles if t.get("live"))
    unread_n = sum(1 for t in tiles if t.get("unread"))
    return {
        "ok": True,
        "display_only": True,
        "chooses_route": False,
        "run_owner": "Cortex",
        "route_owner": "OpenVault FreeRoute",
        "vault_owner": "OpenVault",
        "custody": CUSTODY,
        "gateway": gateway,
        "tiles": tiles,
        "tile_live": live_n,
        "tile_unread": unread_n,
        "admin_crm": {
            "id": "admin-crm",
            "name": "Admin CRM",
            "href": "/admin",
            "not_a_user_app": True,
            "not_airgpt": True,
            "rule": "AirGPT stays a user app tile. Admin CRM is this Control surface.",
        },
        "doc": DOC_PATH,
    }
