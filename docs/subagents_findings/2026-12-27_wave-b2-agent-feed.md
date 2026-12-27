# 2026-12-27 Wave B2 live agent feed

keywords: agent-feed, SSE, allowlist, SSRF, redact, Crew, DMS, Wave B2
main_idea: Live agent timeline lives in dedicated modules (`agent_feed.py`,
`agent_feed_routes.py`) so Wave B1 `crm.py` / `llm_routing.py` cannot collide.
Probes are allowlisted origins + fixed paths. Query never picks a host.
Unread sources are named badges, never green. Approve stays Wave C1.

## Shape

- Aggregator normalizes Crew activity/belt/jobs/runs and optional DMS runs.
- HTTP: `GET /api/agent-feed` snapshot, `GET /api/agent-feed/stream` SSE,
  POST 405 with owner Wave C1. Same AccessGuard as `/v1/*`.
- UI: first paint named absence, EventSource + 5s poll fallback, source/status
  filters without a form.

## Traps

- `test_control_holds_no_key_material` forbids the substrings `api_key`,
  `apikey`, `secret_key`, `private_key` even in redaction key lists. Use
  `token` / `authorization` / `secret` instead.
- GET `/` must not wait on the four Crew probes; first paint is unread, JS fills.
- `<form` is banned on the desk (converse/approve would look like a write).
  Filters are `<select>` only.
- DMS unset is `unconfigured`, not `ok` and not a quiet empty.

## Invariants

Unknown never green. Control holds no keys. POST `/v1/run` stays 405.
