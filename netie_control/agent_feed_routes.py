"""Read-only Live Agent Activity HTTP + SSE. Wave B2.

Mounted by app.create_app. Same AccessGuard as the rest of Control when the
guard is on. Beyond loopback, same read bearer as the rest of Control.
Display only. POST is not a write path.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse, StreamingResponse

from netie_control import agent_feed

router = APIRouter()


def _snapshot(source: str = "", status: str = "") -> dict[str, Any]:
    blob = agent_feed.collect_feed()
    if source or status:
        blob = agent_feed.filter_feed(blob, source=source, status=status)
    return blob


@router.get("/api/agent-feed")
def agent_feed_get(
    source: str = Query("", max_length=40),
    status: str = Query("", max_length=40),
) -> dict[str, Any]:
    """JSON snapshot. source/status filter events, never probe hosts."""
    return _snapshot(source, status)


@router.get("/api/agent-feed/stream")
def agent_feed_stream(
    source: str = Query("", max_length=40),
    status: str = Query("", max_length=40),
    once: bool = Query(False),
) -> StreamingResponse:
    """SSE of the same snapshot. once=1 emits one frame then closes (tests + first paint)."""

    def gen() -> Iterator[bytes]:
        while True:
            blob = _snapshot(source, status)
            payload = json.dumps(blob, separators=(",", ":"), ensure_ascii=True)
            yield f"event: feed\ndata: {payload}\n\n".encode()
            if once:
                break
            time.sleep(agent_feed.FEED_POLL_S)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


def _write_refused(path: str) -> JSONResponse:
    return JSONResponse(
        status_code=405,
        content={
            "code": "not_this_plane",
            "message": (
                "Live agent feed is display-only. Approve/control mutations stay Wave C1. "
                "POST /v1/run stays 405 (Cortex)."
            ),
            "owner": "Wave C1",
            "path": path,
        },
    )


@router.api_route("/api/agent-feed", methods=["POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
def agent_feed_write_refused() -> JSONResponse:
    """Wave C1 owns approve/control. This plane displays."""
    return _write_refused("/api/agent-feed")


@router.api_route(
    "/api/agent-feed/stream", methods=["POST", "PUT", "PATCH", "DELETE"], include_in_schema=False
)
def agent_feed_stream_write_refused() -> JSONResponse:
    return _write_refused("/api/agent-feed/stream")
