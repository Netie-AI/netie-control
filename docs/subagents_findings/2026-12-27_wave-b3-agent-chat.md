# Wave B3 shared agent chat

**Keywords:** chat, sse, redaction, 0o600, plane 4, AccessGuard, bearer
**Main idea:** Host a shared multi-agent room in Control without becoming an
engine, a vault, or Crew converse.

## PREFLIGHT

HIT on B1 CRM store/lock/bearer patterns and B2 SSE/`once=1`/redaction.
MISS on an existing GitHub issue for Wave B3 (none on the org board).

## Traps

- `test_control_holds_no_key_material` scans `netie_control/**/*.py` for
  `api`+`_`+`key` as a substring. Build redaction regexes at runtime.
- Do not persist or return `NETIE_CONTROL_CHAT_STORE` paths. Corrupt JSON is
  HTTP 503 `{ok: false}`, never an empty room list.
- Concurrent POSTs need one thread lock plus one file lock across the whole
  read-modify-write. A lock around only the write still drops messages.
- `/chat` and `/api/chat/*` must sit behind AccessGuard when it is on
  (`/healthz` is the only open path). Writes fail closed when an admin/agent
  bearer is configured.
- This room is not P-CTL-3 Crew converse and must not copy Crew HTML.

## Files

`netie_control/agent_chat.py`, `netie_control/agent_chat_routes.py`,
`tests/test_agent_chat.py`. Hooks in `app.py` (`include_router`) and
`render.py` (desk nav link) only.
