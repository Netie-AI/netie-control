"""Wave B3: shared interactive multi-agent chat room.

Plane 4: this is a room and an API, not an engine. The four 405s stay 405.
OpenVault stays sole key custody. Control does not store provider credentials.
"""

from __future__ import annotations

import json
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from netie_control import access_guard, agent_chat
from netie_control.app import FORBIDDEN, create_app
from tests.test_access_guard import AUD, KID, SIGNER, TEAM, _hdr, _jwks, _token


@pytest.fixture(autouse=True)
def _chat_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "control" / "chat.json"
    monkeypatch.setenv(agent_chat.ENV_STORE, str(path))
    monkeypatch.delenv(agent_chat.ENV_ADMIN, raising=False)
    monkeypatch.delenv(agent_chat.ENV_AGENT, raising=False)
    return path


@pytest.fixture()
def client(_chat_store: Path) -> TestClient:
    return TestClient(create_app())


def _post_msg(
    client: TestClient,
    body: str,
    *,
    room: str = "general",
    sender_id: str = "jian-hong",
    sender_name: str = "Jian Hong",
    sender_kind: str = "human",
    **extra: object,
) -> dict:
    payload = {
        "sender_id": sender_id,
        "sender_name": sender_name,
        "sender_kind": sender_kind,
        "body": body,
    }
    payload.update(extra)
    r = client.post(f"/api/chat/rooms/{room}/messages", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def test_default_general_room_is_auto_created(client: TestClient, _chat_store: Path) -> None:
    r = client.get("/api/chat/rooms")
    assert r.status_code == 200
    blob = r.json()
    assert blob["ok"] is True
    ids = [row["id"] for row in blob["rooms"]]
    assert ids[0] == "general"
    general = blob["rooms"][0]
    assert general["name"] == "general"
    assert "Shared operator room" in general["topic"]
    assert general["message_count"] == 0
    names = {p["name"] for p in general["participants"]}
    assert {"Jian Hong", "Grok Bot", "Claude", "Netie Lead", "Crew", "DMS"} <= names
    dumped = json.dumps(blob)
    assert "chat.json" not in dumped
    assert str(_chat_store) not in dumped
    assert str(_chat_store.parent) not in dumped


def test_create_room_and_paginated_history(client: TestClient) -> None:
    r = client.post(
        "/api/chat/rooms",
        json={
            "name": "Sprint 12",
            "topic": "Wave B3 merge",
            "participants": [
                {"id": "jian-hong", "name": "Jian Hong", "kind": "human"},
                {"id": "grok-bot", "name": "Grok Bot", "kind": "grok_bot"},
            ],
        },
    )
    assert r.status_code == 201
    room = r.json()["room"]
    assert room["id"] == "sprint-12"
    assert room["topic"] == "Wave B3 merge"
    _post_msg(client, "one", room="sprint-12")
    _post_msg(
        client,
        "two from grok",
        room="sprint-12",
        sender_id="grok-bot",
        sender_name="Grok Bot",
        sender_kind="grok_bot",
    )
    _post_msg(
        client,
        "three from claude",
        room="sprint-12",
        sender_id="claude",
        sender_name="Claude",
        sender_kind="claude",
    )
    page = client.get("/api/chat/rooms/sprint-12/messages?after_seq=1&limit=10").json()
    assert page["ok"] is True
    assert [m["seq"] for m in page["messages"]] == [2, 3]
    filtered = client.get(
        "/api/chat/rooms/sprint-12/messages?sender_type=grok_bot"
    ).json()
    assert [m["body"] for m in filtered["messages"]] == ["two from grok"]
    missing = client.get("/api/chat/rooms/no-such/messages")
    assert missing.status_code == 404


def test_shared_context_bundle(client: TestClient) -> None:
    first = _post_msg(client, "ship the room API")
    client.post(
        "/api/chat/rooms/general/pins",
        json={
            "kind": "decision",
            "body": "Agents pull /context. No copy-paste.",
            "url": "https://github.com/Netie-AI/netie-control",
            "created_by": "Jian Hong",
        },
    )
    _post_msg(
        client,
        "ack @Jian Hong",
        sender_id="netie-lead",
        sender_name="Netie Lead",
        sender_kind="netie_agent",
        mentions=["Jian Hong"],
        reply_to_seq=first["message"]["seq"],
        metadata={"pr": "https://github.com/Netie-AI/netie-control/pull/27", "repo": "netie-control"},
    )
    ctx = client.get("/api/chat/rooms/general/context").json()
    assert ctx["ok"] is True
    assert ctx["room"]["id"] == "general"
    assert ctx["pins"][0]["kind"] == "decision"
    assert ctx["pins"][0]["url"].startswith("https://github.com/")
    lead = next(p for p in ctx["participants"] if p["id"] == "netie-lead")
    assert lead["last_seen"]
    assert len(ctx["messages"]) == 2
    md = ctx["as_markdown"]
    assert "Agents pull /context" in md
    assert "Netie Lead" in md
    assert "405" in md
    assert "chat.json" not in json.dumps(ctx)


def test_secret_redaction_on_json_and_sse(client: TestClient) -> None:
    leaked = (
        "token api_key=SUPERSECRET password=hunter2 "
        "sk-abcdefghijklmnopqrstuvwxyz ghp_abcdefghijklmnopqrstuvwxyz "
        "AKIAIOSFODNN7EXAMPLE Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.aa.bb "
        "AIzaSyAabcdefghijklmnopqrs nvapi-abcdefghijklmnop"
    )
    r = _post_msg(client, leaked, metadata={"note": "api_key=SUPERSECRET"})
    msg = r["message"]
    body = msg["body"]
    assert "SUPERSECRET" not in body
    assert "hunter2" not in body
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in body
    assert "ghp_abcdefghijklmnopqrstuvwxyz" not in body
    assert "AKIAIOSFODNN7EXAMPLE" not in body
    assert "AIzaSyAabcdefghijklmnopqrs" not in body
    assert "nvapi-abcdefghijklmnop" not in body
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in body
    assert agent_chat.REDACTED in body
    assert msg["metadata"]["note"] == "api_key=" + agent_chat.REDACTED
    stored = client.get("/api/chat/rooms/general/messages").json()
    dumped = json.dumps(stored)
    assert "SUPERSECRET" not in dumped
    assert "hunter2" not in dumped
    stream = client.get("/api/chat/rooms/general/stream?once=1")
    assert stream.status_code == 200
    assert "text/event-stream" in stream.headers.get("content-type", "")
    assert "event: message" in stream.text
    assert "SUPERSECRET" not in stream.text
    assert "hunter2" not in stream.text
    assert "AKIAIOSFODNN7EXAMPLE" not in stream.text
    assert "event: ping" not in stream.text or "event: message" in stream.text


def test_thirty_concurrent_posts_all_stored(client: TestClient) -> None:
    def _one(i: int) -> int:
        r = client.post(
            "/api/chat/rooms/general/messages",
            json={
                "sender_id": "grok-bot",
                "sender_name": "Grok Bot",
                "sender_kind": "grok_bot",
                "body": f"n{i}",
            },
        )
        return r.status_code

    with ThreadPoolExecutor(max_workers=30) as pool:
        codes = list(pool.map(_one, range(30)))
    assert codes.count(201) == 30, codes
    rows = client.get("/api/chat/rooms/general/messages?limit=200").json()["messages"]
    assert len(rows) == 30
    assert {m["body"] for m in rows} == {f"n{i}" for i in range(30)}
    assert {m["seq"] for m in rows} == set(range(1, 31))


def test_store_file_is_owner_rw_only(client: TestClient, _chat_store: Path) -> None:
    _post_msg(client, "perm check")
    assert _chat_store.is_file()
    mode = stat.S_IMODE(_chat_store.stat().st_mode)
    assert mode == 0o600, oct(mode)
    dir_mode = stat.S_IMODE(_chat_store.parent.stat().st_mode)
    assert dir_mode == 0o700, oct(dir_mode)


def test_corrupt_store_is_503_not_empty_list(client: TestClient, _chat_store: Path) -> None:
    _chat_store.parent.mkdir(parents=True, exist_ok=True)
    _chat_store.write_text("{not-json", encoding="utf-8")
    r = client.get("/api/chat/rooms")
    assert r.status_code == 503
    body = r.json()
    assert body["ok"] is False
    assert "JSON" in body["reason"]
    assert "chat.json" not in json.dumps(body)
    assert str(_chat_store) not in json.dumps(body)
    page = client.get("/chat")
    assert page.status_code == 503
    assert "empty room" in page.text.lower() or "unread" in page.text.lower()


def test_write_bearer_fail_closed_when_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(agent_chat.ENV_ADMIN, "admin-token-16chars")
    monkeypatch.setenv(agent_chat.ENV_AGENT, "agent-token-16chars")
    denied = client.post(
        "/api/chat/rooms/general/messages",
        json={
            "sender_id": "grok-bot",
            "sender_name": "Grok Bot",
            "sender_kind": "grok_bot",
            "body": "no bearer",
        },
    )
    assert denied.status_code == 401
    wrong = client.post(
        "/api/chat/rooms/general/messages",
        json={
            "sender_id": "grok-bot",
            "sender_name": "Grok Bot",
            "sender_kind": "grok_bot",
            "body": "wrong bearer",
        },
        headers={"Authorization": "Bearer nope-token-16chars"},
    )
    assert wrong.status_code == 401
    ok_admin = client.post(
        "/api/chat/rooms/general/messages",
        json={
            "sender_id": "jian-hong",
            "sender_name": "Jian Hong",
            "sender_kind": "human",
            "body": "admin ok",
        },
        headers={"Authorization": "Bearer admin-token-16chars"},
    )
    assert ok_admin.status_code == 201
    ok_agent = client.post(
        "/api/chat/rooms",
        json={"name": "ops", "topic": "agents"},
        headers={"Authorization": "Bearer agent-token-16chars"},
    )
    assert ok_agent.status_code == 201
    listed = client.get("/api/chat/rooms")
    assert listed.status_code == 401
    listed_ok = client.get(
        "/api/chat/rooms",
        headers={"Authorization": "Bearer admin-token-16chars"},
    )
    assert listed_ok.status_code == 200


def test_access_guard_covers_chat_routes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _fetch(url: str) -> bytes:
        return _jwks((KID, SIGNER))

    monkeypatch.setattr(access_guard, "_urllib_fetch", _fetch)
    monkeypatch.setenv(access_guard.ENV_TEAM, TEAM)
    monkeypatch.setenv(access_guard.ENV_AUD, AUD)
    monkeypatch.setenv(agent_chat.ENV_STORE, str(tmp_path / "chat.json"))
    guarded = TestClient(create_app())
    assert guarded.get("/chat").status_code == 403
    assert guarded.get("/api/chat/rooms").status_code == 403
    assert guarded.post("/api/chat/rooms/general/messages", json={}).status_code == 403
    tok = _hdr(_token())
    assert guarded.get("/chat", headers=tok).status_code == 200
    assert guarded.get("/api/chat/rooms", headers=tok).status_code == 200


def test_xss_is_escaped_in_html_helper_and_page(client: TestClient) -> None:
    payload = '<script>alert(1)</script><img src=x onerror=alert(1)>'
    posted = _post_msg(
        client,
        payload,
        sender_name=payload,
        metadata={"url": "javascript:alert(1)"},
    )
    html_row = agent_chat.message_row_html(posted["message"])
    assert "<script>" not in html_row
    assert "<img" not in html_row
    assert "&lt;script&gt;" in html_row
    assert "&lt;img" in html_row
    assert "javascript:" not in html_row
    page = client.get("/chat")
    assert page.status_code == 200
    text = page.text
    assert "<iframe" not in text.lower()
    assert "<form" not in text.lower()
    assert "function esc" in text
    assert "esc(m.body)" in text
    assert "esc(m.sender_name)" in text
    assert "function needToken" in text
    assert "startFetchStream" in text
    assert "getReader" in text
    assert "id=\"authBanner\"" in text or "id='authBanner'" in text
    assert "?token=" not in text
    assert "access_token=" not in text
    assert "<TOKEN>" in text
    assert "Bearer <TOKEN>" in text or "Bearer <TOKEN>" in text.replace("'", "")
    assert payload not in text
    assert "javascript:alert" not in text


def test_forbidden_routes_still_405(client: TestClient) -> None:
    for path in sorted(FORBIDDEN):
        for verb in ("get", "post", "put", "patch", "delete"):
            r = getattr(client, verb)(path)
            assert r.status_code == 405, f"{verb} {path}"
            body = r.json()
            assert body["code"] == "not_this_plane"
            assert body["owner"] == FORBIDDEN[path]["owner"]


def test_sse_last_event_id_and_cleanup(client: TestClient) -> None:
    _post_msg(client, "first")
    _post_msg(client, "second")
    r = client.get(
        "/api/chat/rooms/general/stream?once=1",
        headers={"Last-Event-ID": "1"},
    )
    assert r.status_code == 200
    assert '"seq":2' in r.text
    assert '"seq":1' not in r.text
    ping = client.get("/api/chat/rooms/general/stream?once=1&after_seq=2")
    assert "event: ping" in ping.text
    assert agent_chat.live_stream_count() == 0
    with client.stream("GET", "/api/chat/rooms/general/stream") as stream:
        assert stream.status_code == 200
        next(stream.iter_bytes())
        deadline = time.time() + 2
        while agent_chat.live_stream_count() == 0 and time.time() < deadline:
            time.sleep(0.05)
        assert agent_chat.live_stream_count() >= 1
    deadline = time.time() + 2
    while agent_chat.live_stream_count() != 0 and time.time() < deadline:
        time.sleep(0.05)
    assert agent_chat.live_stream_count() == 0


def test_javascript_links_are_dropped_and_https_kept(client: TestClient) -> None:
    pin = client.post(
        "/api/chat/rooms/general/pins",
        json={"kind": "link", "body": "evil", "url": "javascript:alert(1)"},
    )
    assert pin.status_code == 201
    assert pin.json()["pin"]["url"] == ""
    good = client.post(
        "/api/chat/rooms/general/pins",
        json={
            "kind": "link",
            "body": "repo",
            "url": "https://github.com/Netie-AI/netie-control",
        },
    )
    assert good.json()["pin"]["url"] == "https://github.com/Netie-AI/netie-control"


def test_desk_nav_links_to_chat(client: TestClient) -> None:
    page = client.get("/").text
    assert 'href="/chat"' in page
    assert "Agent chat" in page
    chat = client.get("/chat")
    assert chat.status_code == 200
    assert "Netie Lead" in chat.text
    assert "Grok Bot" in chat.text
    assert "function esc" in chat.text
    assert chat.headers.get("cache-control") == "no-store"


def test_default_store_path_is_private_home_not_tmp() -> None:
    env = os.environ.get(agent_chat.ENV_STORE)
    try:
        os.environ.pop(agent_chat.ENV_STORE, None)
        path = agent_chat.chat_store_path()
    finally:
        if env is not None:
            os.environ[agent_chat.ENV_STORE] = env
    assert path == Path.home() / ".netie" / "control" / "chat.json"
    assert "/tmp" not in str(path)


def test_wave_b1_and_b2_modules_stay_separate() -> None:
    """B1/B2 files exist on main. Chat must not import or reimplement them."""
    root = Path(__file__).resolve().parents[1] / "netie_control"
    for name in ("agent_feed.py", "agent_feed_routes.py", "crm.py", "llm_routing.py"):
        assert (root / name).is_file()
    chat = (root / "agent_chat.py").read_text(encoding="utf-8")
    routes = (root / "agent_chat_routes.py").read_text(encoding="utf-8")
    for blob in (chat, routes):
        assert "from netie_control import crm" not in blob
        assert "from netie_control import agent_feed" not in blob
        assert "from netie_control import llm_routing" not in blob
        assert "/v1/crm/" not in blob
        assert "/api/agent-feed" not in blob
    crm_src = (root / "crm.py").read_text(encoding="utf-8")
    feed_src = (root / "agent_feed.py").read_text(encoding="utf-8")
    assert "/api/chat" not in crm_src
    assert "/api/chat" not in feed_src


def test_reads_fail_closed_when_bearer_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _post_msg(client, "before lock")
    monkeypatch.setenv(agent_chat.ENV_ADMIN, "admin-token-16chars")
    reads = (
        "/api/chat/rooms",
        "/api/chat/rooms/general/messages",
        "/api/chat/rooms/general/context",
        "/api/chat/rooms/general/stream?once=1",
    )
    for path in reads:
        denied = client.get(path)
        assert denied.status_code == 401, path
        wrong = client.get(path, headers={"Authorization": "Bearer nope-token-16chars"})
        assert wrong.status_code == 401, path
        ok = client.get(path, headers={"Authorization": "Bearer admin-token-16chars"})
        assert ok.status_code == 200, path
    page = client.get("/chat")
    assert page.status_code == 200
    assert "authBanner" in page.text
    assert "startFetchStream" in page.text
    assert "?token=" not in page.text


def test_corrupt_general_room_is_503(client: TestClient, _chat_store: Path) -> None:
    _chat_store.parent.mkdir(parents=True, exist_ok=True)
    _chat_store.write_text(json.dumps({"version": 1, "rooms": {"general": []}}), encoding="utf-8")
    r = client.get("/api/chat/rooms")
    assert r.status_code == 503
    body = r.json()
    assert body["ok"] is False
    assert "general" in body["reason"]
    assert str(_chat_store) not in json.dumps(body)
    page = client.get("/chat")
    assert page.status_code == 503


def test_corrupt_messages_is_503_on_reads(client: TestClient, _chat_store: Path) -> None:
    blob = agent_chat.empty_store()
    blob["rooms"]["general"]["messages"] = "not-a-list"
    _chat_store.parent.mkdir(parents=True, exist_ok=True)
    _chat_store.write_text(json.dumps(blob), encoding="utf-8")
    for path in (
        "/api/chat/rooms",
        "/api/chat/rooms/general/messages",
        "/api/chat/rooms/general/context",
    ):
        r = client.get(path)
        assert r.status_code == 503, path
        assert r.json()["ok"] is False
        assert "messages" in r.json()["reason"]
    blob["rooms"]["general"]["messages"] = ["not-an-object"]
    _chat_store.write_text(json.dumps(blob), encoding="utf-8")
    r = client.get("/api/chat/rooms/general/messages")
    assert r.status_code == 503
    assert r.json()["ok"] is False
    assert "message" in r.json()["reason"]


def test_link_metadata_fields_drop_unsafe_schemes(client: TestClient) -> None:
    posted = _post_msg(
        client,
        "links",
        metadata={
            "url": "javascript:alert(1)",
            "pr": "data:text/html,hi",
            "link": "file:///etc/passwd",
            "href": "vbscript:msgbox(1)",
            "repo": "netie-control",
        },
    )
    meta = posted["message"]["metadata"]
    assert meta["url"] == ""
    assert meta["pr"] == ""
    assert meta["link"] == ""
    assert meta["href"] == ""
    assert meta["repo"] == "netie-control"
    stored = client.get("/api/chat/rooms/general/messages").json()
    dumped = json.dumps(stored)
    assert "javascript:" not in dumped
    assert "data:text/html" not in dumped
    assert "file:///" not in dumped
    assert "vbscript:" not in dumped
    ctx = client.get("/api/chat/rooms/general/context").json()
    ctx_dump = json.dumps(ctx)
    assert "javascript:" not in ctx_dump
    stream = client.get("/api/chat/rooms/general/stream?once=1")
    assert "javascript:" not in stream.text
    good = _post_msg(
        client,
        "safe pr",
        metadata={"pr": "https://github.com/Netie-AI/netie-control/pull/27"},
    )
    assert good["message"]["metadata"]["pr"] == (
        "https://github.com/Netie-AI/netie-control/pull/27"
    )


def test_store_parent_oserror_is_503(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv(agent_chat.ENV_STORE, str(blocker / "chat.json"))
    monkeypatch.delenv(agent_chat.ENV_ADMIN, raising=False)
    monkeypatch.delenv(agent_chat.ENV_AGENT, raising=False)
    client = TestClient(create_app())
    r = client.get("/api/chat/rooms")
    assert r.status_code == 503
    body = r.json()
    assert body["ok"] is False
    assert "chat.json" not in json.dumps(body)
    page = client.get("/chat")
    assert page.status_code == 503

    real_open = os.open

    def _boom(path: str | bytes | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        if str(path).endswith(".lock"):
            raise OSError("permission denied")
        return real_open(path, flags, mode)

    store = tmp_path / "ok" / "chat.json"
    monkeypatch.setenv(agent_chat.ENV_STORE, str(store))
    monkeypatch.setattr(os, "open", _boom)
    client2 = TestClient(create_app())
    locked = client2.get("/api/chat/rooms")
    assert locked.status_code == 503
    assert locked.json()["ok"] is False
