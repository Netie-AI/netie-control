"""Shared interactive multi-agent chat room. Wave B3.

Plane 4: Control hosts the room and the API. It does not run models, pick a
route, or hold provider credentials. OpenVault stays sole key custody.

Persists to a private JSON file (NETIE_CONTROL_CHAT_STORE, else
~/.netie/control/chat.json). Directory 0o700, file 0o600, atomic replace.
A thread lock plus a file lock cover the whole read-modify-write so concurrent
agent posts cannot drop a message.

Never returns the filesystem path in an API body. Corrupt JSON is a named
503, not an empty room list.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlparse

from fastapi import HTTPException, Request

from netie_control.render import _css, _esc

ENV_STORE = "NETIE_CONTROL_CHAT_STORE"
ENV_ADMIN = "NETIE_CONTROL_ADMIN_TOKEN"
ENV_AGENT = "NETIE_CONTROL_AGENT_TOKEN"
STORE_VERSION = 1
FILE_MODE = 0o600
DIR_MODE = 0o700
DEFAULT_ROOM_ID = "general"
SENDER_KINDS = frozenset({"human", "grok_bot", "claude", "netie_agent", "system"})
PIN_KINDS = frozenset({"note", "link", "decision"})
BODY_MAX = 8000
NAME_MAX = 80
TOPIC_MAX = 400
ID_MAX = 64
MENTION_MAX = 16
META_MAX_KEYS = 24
META_VAL_MAX = 500
PIN_BODY_MAX = 500
MSG_LIMIT_MAX = 200
CONTEXT_DEFAULT = 50
ROOM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
LINK_META_KEYS = ("url", "pr", "link", "href")
REDACTED = "[redacted]"
PING_S = 15.0
WAIT_SLICE_S = 0.25

_T = TypeVar("_T")
_LOCK = threading.Lock()
_NOTIFY = threading.Condition()
_STREAMS = 0
_STREAMS_LOCK = threading.Lock()


class StoreCorrupt(Exception):
    """Named absence. Callers answer 503 with ok:false. Reason never includes a path."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def chat_store_path() -> Path:
    raw = (os.environ.get(ENV_STORE) or "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".netie" / "control" / "chat.json"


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
            "access_token",
            "refresh_token",
        }
    )


_SECRET_KEYS = _secret_field_names()
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")
_AWS = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_GOOGLE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}")
_NVIDIA = re.compile(r"\bnvapi-[A-Za-z0-9_-]{12,}")
_TOKENISH = re.compile(r"(?i)\b(sk-|ghp_|gho_|ghu_|ghs_|github_pat_)[A-Za-z0-9_-]{8,}")
_INLINE = re.compile(
    r"(?i)\b("
    + "|".join(("api" + "_" + "key", "password", "secret", "token", "authorization"))
    + r")\s*[=:]\s*\S+"
)
_LINK_OK = re.compile(r"^https?://", re.IGNORECASE)


def redact_text(value: Any) -> str:
    """Strip leaked token-shaped substrings before persist or broadcast."""
    text = "" if value is None else str(value)
    text = _BEARER.sub("Bearer " + REDACTED, text)
    text = _AWS.sub(REDACTED, text)
    text = _GOOGLE.sub(REDACTED, text)
    text = _NVIDIA.sub(REDACTED, text)
    text = _TOKENISH.sub(REDACTED, text)
    text = _INLINE.sub(lambda m: m.group(1) + "=" + REDACTED, text)
    return text


def redact_payload(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in list(value.items())[:META_MAX_KEYS]:
            name = str(key).lower()
            if name in _SECRET_KEYS or name.endswith(("_token", "_secret", "_key")):
                out[str(key)[:80]] = REDACTED
            else:
                out[str(key)[:80]] = redact_payload(item)
        return out
    if isinstance(value, list):
        return [redact_payload(item) for item in value[:MENTION_MAX]]
    if isinstance(value, str):
        return redact_text(value)[:META_VAL_MAX]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_text(value)[:META_VAL_MAX]


def safe_link(raw: Any) -> str:
    """http/https only. No javascript:, data:, file:, vbscript:, userinfo, or relative paths."""
    href = redact_text(raw).strip()
    if not href or not _LINK_OK.match(href):
        return ""
    parsed = urlparse(href)
    if parsed.scheme not in {"http", "https"}:
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    if "@" in (parsed.netloc or ""):
        return ""
    if not (parsed.hostname or "").strip():
        return ""
    return href


def sanitize_link_fields(meta: dict[str, Any]) -> dict[str, Any]:
    """Allowlist http(s) on url/pr/link/href. Unsafe schemes become empty, never stored."""
    out = dict(meta)
    for key in LINK_META_KEYS:
        if key in out:
            out[key] = safe_link(out.get(key) or "")
    return out


def default_roster() -> list[dict[str, str]]:
    return [
        {"id": "jian-hong", "name": "Jian Hong", "kind": "human"},
        {"id": "grok-bot", "name": "Grok Bot", "kind": "grok_bot"},
        {"id": "claude", "name": "Claude", "kind": "claude"},
        {"id": "netie-lead", "name": "Netie Lead", "kind": "netie_agent"},
        {"id": "crew", "name": "Crew", "kind": "netie_agent"},
        {"id": "dms", "name": "DMS", "kind": "netie_agent"},
        {"id": "process-engineer", "name": "Process Engineer", "kind": "netie_agent"},
        {"id": "system", "name": "System", "kind": "system"},
    ]


def empty_store() -> dict[str, Any]:
    now = utc_now()
    general = {
        "id": DEFAULT_ROOM_ID,
        "name": "general",
        "topic": (
            "Shared operator room. Jian Hong, Grok Bot, Claude, and Netie agents "
            "talk here. Pull /context instead of copy-paste."
        ),
        "participants": default_roster(),
        "pins": [],
        "messages": [],
        "created_at": now,
        "updated_at": now,
    }
    return {"version": STORE_VERSION, "rooms": {DEFAULT_ROOM_ID: general}}


def _ensure_private_dir(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StoreCorrupt(f"chat store unwritable ({type(exc).__name__})") from None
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


def _read_store(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_store()
    except OSError as exc:
        raise StoreCorrupt(f"chat store unreadable ({type(exc).__name__})") from None
    try:
        blob = json.loads(raw)
    except json.JSONDecodeError:
        raise StoreCorrupt("chat store is not JSON") from None
    if not isinstance(blob, dict):
        raise StoreCorrupt("chat store root must be an object")
    rooms = blob.get("rooms")
    if not isinstance(rooms, dict):
        raise StoreCorrupt("chat store corrupt: rooms is not an object")
    if DEFAULT_ROOM_ID not in rooms:
        rooms[DEFAULT_ROOM_ID] = empty_store()["rooms"][DEFAULT_ROOM_ID]
    elif not isinstance(rooms.get(DEFAULT_ROOM_ID), dict):
        raise StoreCorrupt("chat store corrupt: general is not an object")
    return {"version": STORE_VERSION, "rooms": rooms}


def _write_store(path: Path, blob: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    tmp = path.with_name(path.name + ".tmp")
    payload = json.dumps(blob, indent=2, sort_keys=True).encode("utf-8")
    fd = -1
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
        os.write(fd, payload)
        os.fsync(fd)
    except OSError as exc:
        raise StoreCorrupt(f"chat store unwritable ({type(exc).__name__})") from None
    finally:
        if fd >= 0:
            os.close(fd)
    _chmod_private(tmp)
    try:
        os.replace(str(tmp), str(path))
    except OSError as exc:
        raise StoreCorrupt(f"chat store unwritable ({type(exc).__name__})") from None
    _chmod_private(path)


def _locked(fn: Callable[[dict[str, Any]], _T], *, write: bool) -> _T:
    """Thread lock plus file lock. Writes only when write=True (full RMW)."""
    with _LOCK:
        path = chat_store_path()
        try:
            _ensure_private_dir(path.parent)
            lock_path = path.with_name(path.name + ".lock")
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, FILE_MODE)
        except StoreCorrupt:
            raise
        except OSError as exc:
            raise StoreCorrupt(f"chat store unwritable ({type(exc).__name__})") from None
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
    result = _locked(fn, write=True)
    with _NOTIFY:
        _NOTIFY.notify_all()
    return result


def load() -> dict[str, Any]:
    return _locked(lambda blob: blob, write=False)


def configured_write_tokens() -> tuple[str, ...]:
    out: list[str] = []
    for name in (ENV_ADMIN, ENV_AGENT):
        val = (os.environ.get(name) or "").strip()
        if val:
            out.append(val)
    return tuple(out)


def presented_bearer(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def require_bearer(request: Request) -> str:
    """Fail closed when a chat token is configured and the bearer is missing/wrong.

    Covers every /api/chat/* verb, including reads. Local/dev stays open when
    neither NETIE_CONTROL_ADMIN_TOKEN nor NETIE_CONTROL_AGENT_TOKEN is set.
    """
    tokens = configured_write_tokens()
    if not tokens:
        return "local"
    got = presented_bearer(request)
    for want in tokens:
        if got and len(got) == len(want) and secrets.compare_digest(got, want):
            return "agent"
    raise HTTPException(
        status_code=401,
        detail=(
            "Chat requires a valid bearer (NETIE_CONTROL_ADMIN_TOKEN or "
            "NETIE_CONTROL_AGENT_TOKEN)."
        ),
    )


def require_write(request: Request) -> str:
    """Writes use the same fail-closed bearer as reads."""
    return require_bearer(request)


def _room_or_404(blob: dict[str, Any], room_id: str) -> dict[str, Any]:
    rooms = blob["rooms"]
    room = rooms.get(room_id)
    if not isinstance(room, dict):
        raise HTTPException(status_code=404, detail="room not found")
    return room


def public_participant(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row.get("id") or "")[:ID_MAX],
        "name": str(row.get("name") or "")[:NAME_MAX],
        "kind": str(row.get("kind") or "netie_agent"),
        "last_seen": str(row.get("last_seen") or ""),
    }


def public_pin(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row.get("id") or ""),
        "kind": str(row.get("kind") or "note"),
        "body": str(row.get("body") or ""),
        "url": str(row.get("url") or ""),
        "created_at": str(row.get("created_at") or ""),
        "created_by": str(row.get("created_by") or ""),
    }


def public_message(row: dict[str, Any]) -> dict[str, Any]:
    mentions = row.get("mentions") or []
    if not isinstance(mentions, list):
        mentions = []
    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    if isinstance(meta, dict):
        meta = sanitize_link_fields(meta)
    return {
        "seq": int(row.get("seq") or 0),
        "ts": str(row.get("ts") or ""),
        "sender_id": str(row.get("sender_id") or ""),
        "sender_name": str(row.get("sender_name") or ""),
        "sender_kind": str(row.get("sender_kind") or ""),
        "body": str(row.get("body") or ""),
        "mentions": [str(x)[:NAME_MAX] for x in mentions[:MENTION_MAX]],
        "reply_to_seq": row.get("reply_to_seq"),
        "metadata": meta,
    }


def _room_messages(room: dict[str, Any]) -> list[dict[str, Any]]:
    """Return stored messages. Corrupt shape is a named 503, not an empty list."""
    raw = room.get("messages")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StoreCorrupt("chat store corrupt: messages is not a list")
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise StoreCorrupt("chat store corrupt: message is not an object")
        out.append(item)
    return out


def public_room(room: dict[str, Any], *, include_messages: bool = False) -> dict[str, Any]:
    msgs = _room_messages(room)
    pins = [p for p in (room.get("pins") or []) if isinstance(p, dict)]
    parts = [p for p in (room.get("participants") or []) if isinstance(p, dict)]
    out: dict[str, Any] = {
        "id": str(room.get("id") or ""),
        "name": str(room.get("name") or ""),
        "topic": str(room.get("topic") or ""),
        "participants": [public_participant(p) for p in parts],
        "pin_count": len(pins),
        "message_count": len(msgs),
        "created_at": str(room.get("created_at") or ""),
        "updated_at": str(room.get("updated_at") or ""),
    }
    if include_messages:
        out["messages"] = [public_message(m) for m in msgs]
        out["pins"] = [public_pin(p) for p in pins]
    return out


def list_rooms() -> list[dict[str, Any]]:
    blob = load()
    rooms = [
        public_room(row)
        for row in blob["rooms"].values()
        if isinstance(row, dict)
    ]
    rooms.sort(key=lambda r: (0 if r["id"] == DEFAULT_ROOM_ID else 1, r["id"]))
    return rooms


def _slug(name: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return (text or "room")[:62]


def _parse_participants(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return default_roster()
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="participants must be a list")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw[:40]:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="participant must be an object")
        pid = redact_text(str(item.get("id") or "").strip())[:ID_MAX]
        name = redact_text(str(item.get("name") or "").strip())[:NAME_MAX]
        kind = str(item.get("kind") or "netie_agent").strip().lower()
        if not pid or not ROOM_ID_RE.match(pid):
            raise HTTPException(status_code=400, detail="participant id is invalid")
        if not name:
            raise HTTPException(status_code=400, detail="participant name is required")
        if kind not in SENDER_KINDS:
            raise HTTPException(
                status_code=400,
                detail=f"sender_kind must be one of {sorted(SENDER_KINDS)}",
            )
        if pid in seen:
            continue
        seen.add(pid)
        out.append({"id": pid, "name": name, "kind": kind, "last_seen": ""})
    return out or default_roster()


def create_room(payload: dict[str, Any]) -> dict[str, Any]:
    name = redact_text(str(payload.get("name") or "").strip())[:NAME_MAX]
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    topic = redact_text(str(payload.get("topic") or "").strip())[:TOPIC_MAX]
    room_id = _slug(str(payload.get("id") or name))
    if not ROOM_ID_RE.match(room_id):
        raise HTTPException(status_code=400, detail="room id is invalid")
    parts = _parse_participants(payload.get("participants"))
    now = utc_now()
    row = {
        "id": room_id,
        "name": name,
        "topic": topic,
        "participants": parts,
        "pins": [],
        "messages": [],
        "created_at": now,
        "updated_at": now,
    }

    def _apply(blob: dict[str, Any]) -> dict[str, Any]:
        if room_id in blob["rooms"]:
            raise HTTPException(status_code=409, detail="room already exists")
        blob["rooms"][room_id] = row
        return public_room(row)

    return mutate(_apply)


def _ensure_room_id(room_id: str) -> str:
    rid = (room_id or "").strip()
    if not ROOM_ID_RE.match(rid):
        raise HTTPException(status_code=404, detail="room not found")
    return rid


def list_messages(
    room_id: str,
    *,
    after_seq: int = 0,
    limit: int = 100,
    sender_type: str = "",
) -> dict[str, Any]:
    rid = _ensure_room_id(room_id)
    after = max(int(after_seq or 0), 0)
    cap = min(max(int(limit or 100), 1), MSG_LIMIT_MAX)
    kind = (sender_type or "").strip().lower()
    if kind and kind not in SENDER_KINDS:
        raise HTTPException(
            status_code=400,
            detail=f"sender_type must be one of {sorted(SENDER_KINDS)}",
        )

    def _read(blob: dict[str, Any]) -> dict[str, Any]:
        room = _room_or_404(blob, rid)
        msgs = _room_messages(room)
        picked = [m for m in msgs if int(m.get("seq") or 0) > after]
        if kind:
            picked = [m for m in picked if str(m.get("sender_kind") or "") == kind]
        picked = picked[:cap]
        last = int(picked[-1]["seq"]) if picked else after
        return {
            "ok": True,
            "room_id": rid,
            "messages": [public_message(m) for m in picked],
            "after_seq": after,
            "next_seq": last,
            "limit": cap,
        }

    return _locked(_read, write=False)


def _touch_participant(room: dict[str, Any], sender: dict[str, str], now: str) -> None:
    parts = room.setdefault("participants", [])
    if not isinstance(parts, list):
        room["participants"] = [dict(sender, last_seen=now)]
        return
    for row in parts:
        if isinstance(row, dict) and row.get("id") == sender["id"]:
            row["last_seen"] = now
            if sender.get("name"):
                row["name"] = sender["name"]
            if sender.get("kind"):
                row["kind"] = sender["kind"]
            return
    parts.append(dict(sender, last_seen=now))


def post_message(room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    rid = _ensure_room_id(room_id)
    sender_id = redact_text(str(payload.get("sender_id") or "").strip())[:ID_MAX]
    sender_name = redact_text(str(payload.get("sender_name") or "").strip())[:NAME_MAX]
    sender_kind = str(payload.get("sender_kind") or "").strip().lower()
    body = redact_text(str(payload.get("body") or "")).strip()
    if not sender_id or not ROOM_ID_RE.match(sender_id):
        raise HTTPException(status_code=400, detail="sender_id is required")
    if not sender_name:
        raise HTTPException(status_code=400, detail="sender_name is required")
    if sender_kind not in SENDER_KINDS:
        raise HTTPException(
            status_code=400,
            detail=f"sender_kind must be one of {sorted(SENDER_KINDS)}",
        )
    if not body:
        raise HTTPException(status_code=400, detail="body is required")
    if len(body) > BODY_MAX:
        raise HTTPException(status_code=400, detail=f"body exceeds {BODY_MAX} chars")
    raw_mentions = payload.get("mentions") or []
    if raw_mentions and not isinstance(raw_mentions, list):
        raise HTTPException(status_code=400, detail="mentions must be a list")
    mentions = [
        redact_text(str(x).strip())[:NAME_MAX]
        for x in (raw_mentions or [])[:MENTION_MAX]
        if str(x).strip()
    ]
    reply_raw = payload.get("reply_to_seq")
    reply_to: int | None
    if reply_raw in (None, ""):
        reply_to = None
    else:
        try:
            reply_to = int(reply_raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="reply_to_seq must be an int") from None
        if reply_to < 1:
            raise HTTPException(status_code=400, detail="reply_to_seq must be >= 1")
    meta_raw = payload.get("metadata")
    if meta_raw is None:
        metadata: dict[str, Any] = {}
    elif not isinstance(meta_raw, dict):
        raise HTTPException(status_code=400, detail="metadata must be an object")
    else:
        metadata = redact_payload(meta_raw)
        if not isinstance(metadata, dict):
            metadata = {}
        else:
            metadata = sanitize_link_fields(metadata)

    def _apply(blob: dict[str, Any]) -> dict[str, Any]:
        room = _room_or_404(blob, rid)
        msgs = room.get("messages")
        if msgs is None:
            msgs = []
            room["messages"] = msgs
        elif not isinstance(msgs, list):
            raise StoreCorrupt("chat store corrupt: messages is not a list")
        else:
            for item in msgs:
                if not isinstance(item, dict):
                    raise StoreCorrupt("chat store corrupt: message is not an object")
        if reply_to is not None and not any(
            int(m.get("seq") or 0) == reply_to for m in msgs
        ):
            raise HTTPException(status_code=400, detail="reply_to_seq does not match a message")
        seq = 1
        for m in msgs:
            if isinstance(m, dict):
                seq = max(seq, int(m.get("seq") or 0) + 1)
        now = utc_now()
        row = {
            "seq": seq,
            "ts": now,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "sender_kind": sender_kind,
            "body": body,
            "mentions": mentions,
            "reply_to_seq": reply_to,
            "metadata": metadata,
        }
        msgs.append(row)
        room["updated_at"] = now
        _touch_participant(
            room,
            {"id": sender_id, "name": sender_name, "kind": sender_kind},
            now,
        )
        return public_message(row)

    return mutate(_apply)


def add_pin(room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    rid = _ensure_room_id(room_id)
    kind = str(payload.get("kind") or "note").strip().lower()
    if kind not in PIN_KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of {sorted(PIN_KINDS)}")
    body = redact_text(str(payload.get("body") or "").strip())[:PIN_BODY_MAX]
    if not body:
        raise HTTPException(status_code=400, detail="body is required")
    url = safe_link(payload.get("url") or "")
    created_by = redact_text(str(payload.get("created_by") or "operator").strip())[:NAME_MAX]
    now = utc_now()
    row = {
        "id": uuid.uuid4().hex[:12],
        "kind": kind,
        "body": body,
        "url": url,
        "created_at": now,
        "created_by": created_by or "operator",
    }

    def _apply(blob: dict[str, Any]) -> dict[str, Any]:
        room = _room_or_404(blob, rid)
        pins = room.setdefault("pins", [])
        if not isinstance(pins, list):
            raise StoreCorrupt("chat store corrupt: pins is not a list")
        pins.append(row)
        room["updated_at"] = now
        return public_pin(row)

    return mutate(_apply)


def room_context(room_id: str, *, limit: int = CONTEXT_DEFAULT) -> dict[str, Any]:
    rid = _ensure_room_id(room_id)
    cap = min(max(int(limit or CONTEXT_DEFAULT), 1), MSG_LIMIT_MAX)

    def _read(blob: dict[str, Any]) -> dict[str, Any]:
        room = _room_or_404(blob, rid)
        msgs = [public_message(m) for m in _room_messages(room)]
        recent = msgs[-cap:]
        pins = [public_pin(p) for p in (room.get("pins") or []) if isinstance(p, dict)]
        parts = [public_participant(p) for p in (room.get("participants") or []) if isinstance(p, dict)]
        pub = public_room(room)
        md = context_markdown(pub, pins, parts, recent)
        return {
            "ok": True,
            "room": {
                "id": pub["id"],
                "name": pub["name"],
                "topic": pub["topic"],
                "updated_at": pub["updated_at"],
            },
            "pins": pins,
            "participants": parts,
            "messages": recent,
            "as_markdown": md,
            "rule": (
                "Shared context bundle. Agents pull this instead of copy-paste. "
                "Control does not run a model. POST /v1/run stays 405. "
                "Custody is OpenVault."
            ),
        }

    return _locked(_read, write=False)


def context_markdown(
    room: dict[str, Any],
    pins: list[dict[str, Any]],
    parts: list[dict[str, Any]],
    messages: list[dict[str, Any]],
) -> str:
    lines = [
        f"# Room {room.get('name') or room.get('id')}",
        "",
        f"Topic: {room.get('topic') or '(none)'}",
        "",
        "## Pins",
    ]
    if not pins:
        lines.append("(none)")
    for pin in pins:
        bit = f"- [{pin.get('kind')}] {pin.get('body')}"
        if pin.get("url"):
            bit += f" ({pin['url']})"
        lines.append(bit)
    lines.extend(["", "## Participants"])
    for p in parts:
        seen = p.get("last_seen") or "never"
        lines.append(f"- {p.get('name')} ({p.get('kind')}, id={p.get('id')}, last_seen={seen})")
    lines.extend(["", "## Recent messages"])
    if not messages:
        lines.append("(none)")
    for m in messages:
        reply = f" reply_to={m['reply_to_seq']}" if m.get("reply_to_seq") else ""
        lines.append(
            f"- [{m.get('seq')}] {m.get('ts')} {m.get('sender_name')} "
            f"<{m.get('sender_kind')}>{reply}: {m.get('body')}"
        )
    lines.extend(
        [
            "",
            (
                "Control is plane 4. It does not pick a route or hold keys. "
                "/v1/secrets /v1/route /v1/goal /v1/run stay 405."
            ),
        ]
    )
    return "\n".join(lines) + "\n"


def wait_messages(room_id: str, after_seq: int, timeout: float) -> list[dict[str, Any]]:
    """Block until a message with seq > after_seq exists, or timeout."""
    rid = _ensure_room_id(room_id)
    deadline = time.monotonic() + max(float(timeout), 0.0)
    after = max(int(after_seq or 0), 0)
    while True:
        blob = list_messages(rid, after_seq=after, limit=MSG_LIMIT_MAX)
        msgs = blob["messages"]
        if msgs:
            return msgs
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return []
        with _NOTIFY:
            _NOTIFY.wait(timeout=min(remaining, WAIT_SLICE_S))


def live_stream_count() -> int:
    with _STREAMS_LOCK:
        return _STREAMS


def iter_sse(
    room_id: str,
    *,
    after_seq: int = 0,
    once: bool = False,
    ping_s: float = PING_S,
) -> Iterator[bytes]:
    """Yield SSE frames. Cleans the live-stream count on GeneratorExit/disconnect."""
    global _STREAMS
    rid = _ensure_room_id(room_id)
    seq = max(int(after_seq or 0), 0)
    with _STREAMS_LOCK:
        _STREAMS += 1
    try:
        # Confirm the room exists (404 before a hanging stream).
        list_messages(rid, after_seq=seq, limit=1)
        while True:
            wait = 0.0 if once else ping_s
            msgs = wait_messages(rid, seq, wait)
            if msgs:
                for msg in msgs:
                    seq = int(msg["seq"])
                    payload = json.dumps(msg, separators=(",", ":"), ensure_ascii=True)
                    yield f"id: {seq}\nevent: message\ndata: {payload}\n\n".encode()
                if once:
                    return
            else:
                yield b"event: ping\ndata: {}\n\n"
                if once:
                    return
    finally:
        with _STREAMS_LOCK:
            _STREAMS = max(0, _STREAMS - 1)


def message_row_html(msg: dict[str, Any]) -> str:
    """Server-side row used by tests and any noscript render. Every field goes through esc."""
    kind = _esc(msg.get("sender_kind") or "")
    name = _esc(msg.get("sender_name") or "")
    body = _esc(msg.get("body") or "")
    ts = _esc(msg.get("ts") or "")
    seq = _esc(msg.get("seq") or "")
    reply = ""
    if msg.get("reply_to_seq"):
        reply = f'<p class="chat-reply">reply to #{_esc(msg.get("reply_to_seq"))}</p>'
    href = safe_link((msg.get("metadata") or {}).get("url") if isinstance(msg.get("metadata"), dict) else "")
    link = f' <a href="{_esc(href)}" rel="noopener">{_esc(href)}</a>' if href else ""
    return (
        f'<article class="chat-msg" data-kind="{kind}" data-seq="{seq}">'
        f'<span class="chat-kind">{kind}</span>'
        f"<strong>{name}</strong> <time>{ts}</time>"
        f"{reply}<p>{body}{link}</p></article>"
    )


def corrupt_response(exc: StoreCorrupt) -> dict[str, Any]:
    return {"ok": False, "reason": exc.reason}


def chat_page_html() -> str:
    """Chrome only. Messages load over fetch/SSE. User fields are escaped in JS."""
    roster = default_roster()
    chips = "".join(
        (
            f'<button type="button" class="chat-chip" data-mention="{_esc(p["name"])}" '
            f'data-kind="{_esc(p["kind"])}">{_esc(p["name"])}</button>'
        )
        for p in roster
    )
    senders = "".join(
        f'<option value="{_esc(p["id"])}" data-kind="{_esc(p["kind"])}" '
        f'data-name="{_esc(p["name"])}">{_esc(p["name"])}</option>'
        for p in roster
        if p["kind"] != "system"
    )
    return (
        "<!doctype html><html lang=\"en\" class=\"chat-page\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>Netie agent chat</title>"
        f"<style>{_css()}</style></head><body>"
        '<div class="app chat-app">'
        '<aside class="rail">'
        '<p class="rail__wordmark">Netie Control<small>shared agent chat · plane 4</small></p>'
        "<nav>"
        '<a href="/">Operator desk</a>'
        '<a href="/chat" class="is-on">Agent chat</a>'
        '<a href="/v1/contract">Contract</a>'
        "</nav>"
        '<p class="rail__label">Rooms</p>'
        '<div id="roomList" class="chat-rooms"><p class="absent">Loading rooms.</p></div>'
        '<p class="rail__label">Roster</p>'
        f'<div class="chat-chips">{chips}</div>'
        '<p class="absent">Crew converse stays :8020. This room is shared context, '
        "not a third orchestrator. /v1/run stays 405. OpenVault holds keys.</p>"
        "</aside>"
        '<main class="stage chat-stage">'
        '<div class="pane__head">'
        "<h1 id=\"roomTitle\">general</h1>"
        '<span class="live is-unread" id="liveDot">sse unread</span>'
        '<div class="toolbar">'
        '<input id="chatBearer" placeholder="bearer (if configured)" autocomplete="off" />'
        '<button type="button" id="saveBearer">Use token</button>'
        '<button type="button" id="copyCurl">Copy API curl</button>'
        '<button type="button" id="copyContext">Copy context</button>'
        '<a class="btn" href="/">Desk</a>'
        "</div></div>"
        '<div class="banner bad is-hid" id="authBanner">Chat APIs need the bearer when configured. '
        "Stored in this tab only. Never put it in the URL.</div>"
        '<p class="chat-topic" id="roomTopic"></p>'
        '<div class="chat-layout">'
        '<section class="chat-thread" aria-label="Messages">'
        '<div id="msgs" class="chat-msgs"><p class="absent">Loading messages.</p></div>'
        '<div class="chat-compose">'
        '<p class="chat-quote is-hid" id="replyQuote"></p>'
        '<label class="chat-sender">From <select id="senderSel">'
        f"{senders}</select></label>"
        '<textarea id="draft" rows="3" placeholder="Message the room. @mention with the chips.">'
        "</textarea>"
        '<div class="chat-compose__row">'
        f'<div class="chat-chips chat-chips--compose">{chips}</div>'
        '<button type="button" class="btn" id="sendBtn">Send</button>'
        "</div>"
        '<p class="absent" id="composeMsg"></p>'
        "</div></section>"
        '<aside class="chat-side" aria-label="Shared context">'
        "<h2>Pinned context</h2>"
        '<div id="pins"><p class="absent">No pins yet.</p></div>'
        '<div class="chat-pin-form">'
        '<select id="pinKind"><option value="note">note</option>'
        '<option value="decision">decision</option>'
        '<option value="link">link</option></select>'
        '<input id="pinBody" placeholder="decision / note" />'
        '<input id="pinUrl" placeholder="https://…" />'
        '<button type="button" class="btn btn-ghost" id="pinBtn">Pin</button>'
        "</div>"
        '<p class="absent" id="pinMsg"></p>'
        "<h2>API</h2>"
        "<p>Agents pull <code>GET /api/chat/rooms/&lt;id&gt;/context</code> for the "
        "full bundle. Copy helpers never include a real secret; they print "
        "<code>&lt;TOKEN&gt;</code>.</p>"
        '<pre id="curlBox" class="chat-curl"></pre>'
        "</aside></div>"
        '<footer class="legal">Shared agent chat. Display and persist only. Holds no keys. '
        "Owns no route decision. <code>/v1/secrets</code> <code>/v1/route</code> "
        "<code>/v1/goal</code> <code>/v1/run</code> stay 405. Not Crew composer. "
        "Not Wave B1 CRM. Not Wave B2 feed.</footer>"
        "</main></div>"
        "<script>\n"
        + _CHAT_JS
        + "\n</script></body></html>"
    )


# JS is a plain string so braces stay literal. esc() is mandatory on every field.
_CHAT_JS = r"""
(function () {
  var KEY = "netie-chat-bearer";
  var roomId = "general";
  var afterSeq = 0;
  var replyTo = null;
  var es = null;
  var pollTimer = null;
  var fetchAbort = null;
  var roomsCache = [];
  var msgsBySeq = {};
  function esc(x) {
    return String(x == null ? "" : x)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function token() {
    return sessionStorage.getItem(KEY)
      || sessionStorage.getItem("netie-admin-bearer")
      || sessionStorage.getItem("netie-control-bearer")
      || "";
  }
  function headers(json) {
    var h = { "Accept": "application/json" };
    if (json) h["Content-Type"] = "application/json";
    var t = token();
    if (t) h["Authorization"] = "Bearer " + t;
    return h;
  }
  function safeHref(raw) {
    var s = String(raw || "").trim();
    if (!/^https?:\/\//i.test(s)) return "";
    try {
      var u = new URL(s);
      if (u.username || u.password) return "";
      if (u.protocol !== "http:" && u.protocol !== "https:") return "";
      return u.href;
    } catch (e) { return ""; }
  }
  function avatar(kind, name) {
    var k = String(kind || "");
    var n = String(name || "").toLowerCase();
    var fill = {
      human: "#a8c95f", grok_bot: "#7ec8a3", claude: "#c99a6a",
      netie_agent: "#4fc48c", system: "#8a938a"
    }[k] || "#8a938a";
    var glyph = "•";
    if (k === "human") glyph = "JH";
    else if (k === "grok_bot") glyph = "G";
    else if (k === "claude") glyph = "C";
    else if (k === "system") glyph = "S";
    else if (n.indexOf("lead") >= 0) glyph = "NL";
    else if (n.indexOf("dms") >= 0) glyph = "D";
    else if (n.indexOf("crew") >= 0) glyph = "Cr";
    else if (n.indexOf("process") >= 0) glyph = "PE";
    else glyph = esc((name || "?").slice(0, 1).toUpperCase());
    return '<svg viewBox="0 0 32 32" class="chat-av" aria-hidden="true">'
      + '<rect width="32" height="32" rx="10" fill="' + fill + '"/>'
      + '<text x="16" y="21" text-anchor="middle" font-size="11" font-weight="700" '
      + 'fill="#121512">' + esc(glyph) + "</text></svg>";
  }
  function setLive(ok, detail) {
    var dot = document.getElementById("liveDot");
    dot.textContent = detail;
    dot.className = ok ? "live" : "live is-unread";
  }
  function needToken() {
    var ban = document.getElementById("authBanner");
    if (ban) {
      ban.className = "banner bad";
      ban.textContent = "Chat APIs need the bearer. Stored in this tab only. Never put it in the URL.";
    }
    var input = document.getElementById("chatBearer");
    if (input) input.focus();
    setLive(false, "auth unread");
  }
  function clearNeedToken() {
    var ban = document.getElementById("authBanner");
    if (ban) {
      ban.className = "banner bad is-hid";
      ban.textContent = "Chat APIs need the bearer when configured. Stored in this tab only. Never put it in the URL.";
    }
  }
  function api(path, opt) {
    return fetch(path, Object.assign({ headers: headers(!!(opt && opt.body)), cache: "no-store" }, opt || {}))
      .then(function (r) {
        if (r.status === 401) needToken();
        return r.json().then(function (j) { return { status: r.status, body: j }; })
          .catch(function () { return { status: r.status, body: { ok: false, reason: "not JSON" } }; });
      });
  }
  function curlSample() {
    return "curl -sS -X POST " + location.origin + "/api/chat/rooms/" + encodeURIComponent(roomId)
      + "/messages \\\n  -H 'Authorization: Bearer <TOKEN>' \\\n"
      + "  -H 'Content-Type: application/json' \\\n"
      + "  -d '{\"sender_id\":\"grok-bot\",\"sender_name\":\"Grok Bot\","
      + "\"sender_kind\":\"grok_bot\",\"body\":\"hello from Grok Bot\"}'";
  }
  function paintCurl() {
    document.getElementById("curlBox").textContent = curlSample();
  }
  function quoteFor(seq) {
    var m = msgsBySeq[seq];
    if (!m) return "";
    return esc(m.sender_name) + ": " + esc(String(m.body || "").slice(0, 140));
  }
  function renderMsg(m) {
    var href = safeHref(m.metadata && (m.metadata.url || m.metadata.pr || m.metadata.link));
    var link = href ? ' <a href="' + esc(href) + '" rel="noopener">' + esc(href) + "</a>" : "";
    var reply = m.reply_to_seq
      ? '<p class="chat-reply">reply to #' + esc(m.reply_to_seq) + " — " + quoteFor(m.reply_to_seq) + "</p>"
      : "";
    return '<article class="chat-msg" data-kind="' + esc(m.sender_kind) + '" data-seq="' + esc(m.seq) + '">'
      + avatar(m.sender_kind, m.sender_name)
      + '<div class="chat-msg__body"><header><strong>' + esc(m.sender_name) + "</strong>"
      + '<span class="chat-badge" data-kind="' + esc(m.sender_kind) + '">' + esc(m.sender_kind) + "</span>"
      + "<time>" + esc(m.ts) + "</time>"
      + '<button type="button" class="btn btn-ghost" data-reply="' + esc(m.seq) + '">Reply</button>'
      + "</header>" + reply + "<p>" + esc(m.body) + link + "</p></div></article>";
  }
  function paintMsgs(rows, reset) {
    var box = document.getElementById("msgs");
    if (reset) {
      box.innerHTML = "";
      msgsBySeq = {};
    }
    if (!rows.length && !box.children.length) {
      box.innerHTML = '<p class="absent">No messages yet. Agents POST /api/chat/rooms/'
        + esc(roomId) + "/messages.</p>";
      return;
    }
    rows.forEach(function (m) {
      if (!m || msgsBySeq[m.seq]) return;
      msgsBySeq[m.seq] = m;
      if (box.querySelector(".absent")) box.innerHTML = "";
      box.insertAdjacentHTML("beforeend", renderMsg(m));
      afterSeq = Math.max(afterSeq, Number(m.seq) || 0);
    });
    box.querySelectorAll("[data-reply]").forEach(function (btn) {
      btn.onclick = function () {
        replyTo = Number(btn.getAttribute("data-reply"));
        var q = document.getElementById("replyQuote");
        q.className = "chat-quote";
        q.innerHTML = "Replying to #" + esc(replyTo) + " — " + quoteFor(replyTo)
          + ' <button type="button" id="clearReply">cancel</button>';
        var c = document.getElementById("clearReply");
        if (c) c.onclick = function () {
          replyTo = null;
          q.className = "chat-quote is-hid";
          q.textContent = "";
        };
      };
    });
    box.scrollTop = box.scrollHeight;
    var countEl = document.querySelector('[data-room="' + roomId + '"] small');
    if (countEl) countEl.textContent = Object.keys(msgsBySeq).length + " msgs";
  }
  function paintRooms(rooms) {
    roomsCache = rooms || [];
    var html = "";
    roomsCache.forEach(function (r) {
      var on = r.id === roomId ? " is-on" : "";
      html += '<button type="button" class="chat-room' + on + '" data-room="' + esc(r.id) + '">'
        + "<strong>" + esc(r.name) + "</strong><small>" + esc(r.message_count) + " msgs</small></button>";
    });
    document.getElementById("roomList").innerHTML = html || '<p class="absent">No rooms.</p>';
    document.querySelectorAll("[data-room]").forEach(function (btn) {
      btn.onclick = function () { openRoom(btn.getAttribute("data-room")); };
    });
  }
  function paintPins(pins) {
    if (!pins || !pins.length) {
      document.getElementById("pins").innerHTML = '<p class="absent">No pins yet.</p>';
      return;
    }
    var html = "<ul class=\"chat-pins\">";
    pins.forEach(function (p) {
      var href = safeHref(p.url);
      html += "<li><span class=\"tag\">" + esc(p.kind) + "</span> " + esc(p.body)
        + (href ? ' <a href="' + esc(href) + '" rel="noopener">' + esc(href) + "</a>" : "")
        + "</li>";
    });
    html += "</ul>";
    document.getElementById("pins").innerHTML = html;
  }
  function paintMeta(ctx) {
    var room = (ctx && ctx.room) || {};
    document.getElementById("roomTitle").textContent = room.name || roomId;
    document.getElementById("roomTopic").textContent = room.topic || "";
    paintPins(ctx && ctx.pins);
  }
  function stopStream() {
    if (es) { es.close(); es = null; }
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    if (fetchAbort) { fetchAbort.abort(); fetchAbort = null; }
  }
  function handleSseBlock(block) {
    var event = "message";
    var data = "";
    String(block || "").split("\n").forEach(function (line) {
      if (line.indexOf("event:") === 0) event = line.slice(6).trim();
      else if (line.indexOf("data:") === 0) data += line.slice(5).trim();
    });
    if (event === "ping") { setLive(true, "sse live"); return; }
    if (event === "message" && data) {
      try { paintMsgs([JSON.parse(data)], false); setLive(true, "sse live"); }
      catch (e) { setLive(false, "sse unread"); }
    }
  }
  function startPoll() {
    if (pollTimer) return;
    pollTimer = setInterval(function () {
      api("/api/chat/rooms/" + encodeURIComponent(roomId) + "/messages?after_seq=" + afterSeq)
        .then(function (r) {
          if (r.status === 401) return;
          if (r.status === 503 && r.body && r.body.ok === false) {
            setLive(false, "store unread");
            return;
          }
          if (r.status === 200) paintMsgs((r.body && r.body.messages) || [], false);
        });
    }, 4000);
  }
  function startFetchStream() {
    var url = "/api/chat/rooms/" + encodeURIComponent(roomId) + "/stream?after_seq=" + afterSeq;
    var ctrl = new AbortController();
    fetchAbort = ctrl;
    var h = headers(false);
    h["Accept"] = "text/event-stream";
    fetch(url, { headers: h, signal: ctrl.signal, cache: "no-store" }).then(function (r) {
      if (r.status === 401) { needToken(); return; }
      if (!r.body || !r.body.getReader) { startPoll(); return; }
      setLive(true, "sse live");
      var reader = r.body.getReader();
      var decoder = new TextDecoder();
      var buf = "";
      function pump() {
        return reader.read().then(function (chunk) {
          if (chunk.done) { startPoll(); return; }
          buf += decoder.decode(chunk.value, { stream: true });
          var parts = buf.split("\n\n");
          buf = parts.pop();
          parts.forEach(handleSseBlock);
          return pump();
        });
      }
      return pump();
    }).catch(function () {
      if (ctrl.signal.aborted) return;
      startPoll();
    });
  }
  function startStream() {
    stopStream();
    if (token()) { startFetchStream(); return; }
    if (!window.EventSource) { startPoll(); setLive(false, "sse unread · poll"); return; }
    es = new EventSource("/api/chat/rooms/" + encodeURIComponent(roomId) + "/stream?after_seq=" + afterSeq);
    es.addEventListener("message", function (ev) {
      try { paintMsgs([JSON.parse(ev.data)], false); setLive(true, "sse live"); }
      catch (e) { setLive(false, "sse unread"); }
    });
    es.addEventListener("ping", function () { setLive(true, "sse live"); });
    es.onerror = function () {
      setLive(false, "sse unread · poll");
      if (es) { es.close(); es = null; }
      startPoll();
    };
  }
  function openRoom(id) {
    roomId = id || "general";
    afterSeq = 0;
    replyTo = null;
    document.getElementById("replyQuote").className = "chat-quote is-hid";
    paintCurl();
    Promise.all([
      api("/api/chat/rooms"),
      api("/api/chat/rooms/" + encodeURIComponent(roomId) + "/context?limit=100")
    ]).then(function (parts) {
      var list = parts[0], ctx = parts[1];
      if (list.status === 401 || ctx.status === 401) {
        document.getElementById("msgs").innerHTML =
          '<p class="absent">Auth unread. Enter the bearer in the header bar.</p>';
        return;
      }
      if (list.status === 503 || ctx.status === 503) {
        setLive(false, "store unread");
        document.getElementById("msgs").innerHTML =
          '<p class="absent">Chat store unread. Named absence, not an empty room.</p>';
        return;
      }
      paintRooms((list.body && list.body.rooms) || []);
      if (ctx.status === 200) {
        paintMeta(ctx.body);
        paintMsgs((ctx.body && ctx.body.messages) || [], true);
      }
      startStream();
    }).catch(function (err) {
      setLive(false, "unread: " + err);
    });
  }
  function sender() {
    var sel = document.getElementById("senderSel");
    var opt = sel.options[sel.selectedIndex];
    return {
      sender_id: sel.value,
      sender_name: opt.getAttribute("data-name") || opt.textContent,
      sender_kind: opt.getAttribute("data-kind") || "human"
    };
  }
  document.getElementById("saveBearer").onclick = function () {
    sessionStorage.setItem(KEY, document.getElementById("chatBearer").value.trim());
    clearNeedToken();
    openRoom(roomId);
  };
  document.getElementById("sendBtn").onclick = function () {
    var body = document.getElementById("draft").value;
    var payload = Object.assign(sender(), { body: body, mentions: [] });
    if (replyTo) payload.reply_to_seq = replyTo;
    api("/api/chat/rooms/" + encodeURIComponent(roomId) + "/messages", {
      method: "POST", body: JSON.stringify(payload)
    }).then(function (r) {
      var el = document.getElementById("composeMsg");
      if (r.status === 200 || r.status === 201) {
        el.textContent = "";
        document.getElementById("draft").value = "";
        replyTo = null;
        document.getElementById("replyQuote").className = "chat-quote is-hid";
        if (r.body && r.body.message) paintMsgs([r.body.message], false);
      } else {
        el.textContent = (r.body && (r.body.detail || r.body.reason)) || ("HTTP " + r.status);
      }
    });
  };
  document.getElementById("pinBtn").onclick = function () {
    var payload = {
      kind: document.getElementById("pinKind").value,
      body: document.getElementById("pinBody").value,
      url: document.getElementById("pinUrl").value,
      created_by: sender().sender_name
    };
    api("/api/chat/rooms/" + encodeURIComponent(roomId) + "/pins", {
      method: "POST", body: JSON.stringify(payload)
    }).then(function (r) {
      var el = document.getElementById("pinMsg");
      if (r.status === 200 || r.status === 201) {
        el.textContent = "";
        document.getElementById("pinBody").value = "";
        document.getElementById("pinUrl").value = "";
        return api("/api/chat/rooms/" + encodeURIComponent(roomId) + "/context?limit=1")
          .then(function (c) { if (c.status === 200) paintPins(c.body.pins); });
      }
      el.textContent = (r.body && (r.body.detail || r.body.reason)) || ("HTTP " + r.status);
    });
  };
  document.querySelectorAll("[data-mention]").forEach(function (btn) {
    btn.onclick = function () {
      var ta = document.getElementById("draft");
      var name = btn.getAttribute("data-mention") || "";
      ta.value = (ta.value ? ta.value + " " : "") + "@" + name + " ";
      ta.focus();
    };
  });
  document.getElementById("copyCurl").onclick = function () {
    var text = curlSample();
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text);
    document.getElementById("composeMsg").textContent = "curl copied (bearer is <TOKEN>)";
  };
  document.getElementById("copyContext").onclick = function () {
    api("/api/chat/rooms/" + encodeURIComponent(roomId) + "/context").then(function (r) {
      var md = (r.body && r.body.as_markdown) || "";
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(md);
      document.getElementById("composeMsg").textContent = "context bundle copied";
    });
  };
  if (token()) document.getElementById("chatBearer").value = token();
  paintCurl();
  openRoom("general");
})();
"""
