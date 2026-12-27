"""Shared agent-chat HTTP + SSE. Wave B3.

Mounted by app.create_app. Same AccessGuard as the rest of Control when the
guard is on. Every /api/chat/* route needs a bearer when
NETIE_CONTROL_ADMIN_TOKEN or NETIE_CONTROL_AGENT_TOKEN is configured
(fail closed on reads and writes).
"""

from __future__ import annotations

import html
from typing import Any

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from netie_control import agent_chat

router = APIRouter()


def _svc_unavailable(exc: agent_chat.StoreCorrupt) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content=agent_chat.corrupt_response(exc),
        headers={"Cache-Control": "no-store"},
    )


def _ok(content: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(content, status_code=status, headers={"Cache-Control": "no-store"})


@router.get("/chat", response_class=HTMLResponse)
def chat_page() -> HTMLResponse:
    try:
        agent_chat.list_rooms()
    except agent_chat.StoreCorrupt as exc:
        return HTMLResponse(
            (
                "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                "<title>Chat unread</title></head><body>"
                f'<p class="absent">{html.escape(exc.reason)}</p>'
                "<p>Named absence, not an empty room. Control does not invent chat history.</p>"
                "</body></html>"
            ),
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )
    return HTMLResponse(agent_chat.chat_page_html(), headers={"Cache-Control": "no-store"})


@router.get("/api/chat/rooms")
def chat_rooms_list(request: Request) -> JSONResponse:
    agent_chat.require_bearer(request)
    try:
        rooms = agent_chat.list_rooms()
    except agent_chat.StoreCorrupt as exc:
        return _svc_unavailable(exc)
    return _ok({"ok": True, "rooms": rooms})


@router.post("/api/chat/rooms")
def chat_rooms_create(request: Request, payload: dict[str, Any]) -> JSONResponse:
    agent_chat.require_write(request)
    try:
        room = agent_chat.create_room(payload or {})
    except agent_chat.StoreCorrupt as exc:
        return _svc_unavailable(exc)
    return _ok({"ok": True, "room": room}, status=201)


@router.get("/api/chat/rooms/{room_id}/messages")
def chat_messages_list(
    room_id: str,
    request: Request,
    after_seq: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=agent_chat.MSG_LIMIT_MAX),
    sender_type: str = Query("", max_length=40),
) -> JSONResponse:
    agent_chat.require_bearer(request)
    try:
        blob = agent_chat.list_messages(
            room_id, after_seq=after_seq, limit=limit, sender_type=sender_type
        )
    except agent_chat.StoreCorrupt as exc:
        return _svc_unavailable(exc)
    return _ok(blob)


@router.post("/api/chat/rooms/{room_id}/messages")
def chat_messages_post(room_id: str, request: Request, payload: dict[str, Any]) -> JSONResponse:
    agent_chat.require_write(request)
    try:
        msg = agent_chat.post_message(room_id, payload or {})
    except agent_chat.StoreCorrupt as exc:
        return _svc_unavailable(exc)
    return _ok({"ok": True, "message": msg}, status=201)


@router.get("/api/chat/rooms/{room_id}/context")
def chat_context(
    room_id: str,
    request: Request,
    limit: int = Query(agent_chat.CONTEXT_DEFAULT, ge=1, le=agent_chat.MSG_LIMIT_MAX),
) -> JSONResponse:
    agent_chat.require_bearer(request)
    try:
        blob = agent_chat.room_context(room_id, limit=limit)
    except agent_chat.StoreCorrupt as exc:
        return _svc_unavailable(exc)
    return _ok(blob)


@router.get("/api/chat/rooms/{room_id}/stream", response_model=None)
def chat_stream(
    room_id: str,
    request: Request,
    after_seq: int = Query(0, ge=0),
    once: bool = Query(False),
    last_event_id: str | None = Header(None, alias="Last-Event-ID"),
) -> StreamingResponse | JSONResponse:
    agent_chat.require_bearer(request)
    start = after_seq
    if last_event_id and str(last_event_id).strip().isdigit():
        start = max(start, int(str(last_event_id).strip()))
    try:
        agent_chat.list_messages(room_id, after_seq=start, limit=1)
    except agent_chat.StoreCorrupt as exc:
        return _svc_unavailable(exc)
    return StreamingResponse(
        agent_chat.iter_sse(room_id, after_seq=start, once=once),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/chat/rooms/{room_id}/pins")
def chat_pins_post(room_id: str, request: Request, payload: dict[str, Any]) -> JSONResponse:
    agent_chat.require_write(request)
    try:
        pin = agent_chat.add_pin(room_id, payload or {})
    except agent_chat.StoreCorrupt as exc:
        return _svc_unavailable(exc)
    return _ok({"ok": True, "pin": pin}, status=201)
