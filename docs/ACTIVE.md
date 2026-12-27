# ACTIVE - what exists in Netie Control and where

| Path | What |
|---|---|
| `netie_control/app.py` | FastAPI app. Routes, four 405 refusals, `GET /v1/contract` `GET /v1/coordinate` `GET /v1/belt` `GET /v1/fleet` `GET /v1/you` `GET /v1/pickup` `GET /v1/gate` `GET /v1/board` `GET /v1/ops` (15s poll) `GET /v1/pads` `GET /v1/sidecar` `GET /v1/plans` `GET /v1/prompts` `GET /v1/fetch` `GET /v1/launchers` display proxies, Constructor sketch at `/constructor/` (missing skin is HTML 503 unread), Admin CRM at `/admin` + `/v1/crm/*` (bearer) + `GET /v1/llm-routing` (bearer) + `GET /v1/invite/{token}`. Wave B2 mounts `agent_feed_routes` at `GET /api/agent-feed` + SSE `/api/agent-feed/stream`. Wave B3 mounts `agent_chat_routes` (`/chat`, `/api/chat/*`). Wave C1 mounts `devices_routes` (`/devices`, `/v1/devices*`). Wave C2 mounts `ops_health` (`/ops/health`, `/api/ops/*`). `ReadAuth` (always): loopback open, else bearer or AccessGuard |
| `netie_control/read_auth.py` | Bearer on read routes beyond direct loopback. Accepts read/admin/agent tokens. Proxied/tunnelled peers are not loopback. Defers when AccessGuard is on |
| `netie_control/crm.py` | Wave B1 Admin CRM. Accounts, roles/status, invite and DMS/Crew guest-trial links. JSON persist. Fail-closed admin bearer. Not AirGPT. |
| `netie_control/llm_routing.py` | Wave B1 read-only OpenVault gateway readiness + NAS app tiles (AirGPT, DMS, Crew, ad-studio, Owner Console). Display only. No route choice. |
| `docs/SHARED_LLM_ROUTING.md` | NAS app env/config contract: every app routes LLM calls through OpenVault (`OpenVault -> Gemini shim / Claude API / Claude shim`) |
| `netie_control/agent_feed.py` | Wave B2 read-only aggregator. Allowlisted Crew `/crew/activity` `/crew/belt` `/crew/jobs` `/crew/runs` plus configured DMS. SSRF guard, redaction, partial feed + per-source health. Writes nothing. |
| `netie_control/agent_feed_routes.py` | Wave B2 JSON snapshot + SSE. Display only. POST 405 (Wave C1 owns approve). Same AccessGuard as the rest of Control. |
| `netie_control/agent_chat.py` | Shared multi-agent chat store, redaction, SSE waiters, `/chat` HTML. Private `0o700`/`0o600` JSON. Not Crew converse |
| `netie_control/agent_chat_routes.py` | Chat HTTP + SSE. Reads and writes fail closed when admin/agent bearer is configured |
| `netie_control/devices.py` | Wave C1 governed NAS / MSI PC actions. Owner bearer. Crew `/crew/confirms/{id}` + computers/laptop. Refuses :5000 / :8020 restart, raw shell, credentials |
| `netie_control/devices_routes.py` | `/devices` UI + `/v1/devices*` create/approve/reject/audit. Fail closed. Does not import CRM, feed, or chat |
| `netie_control/llm_policy.py` | Wave C2 owner policy records: dms/crew/crew-preview Claude-first, guest-trial Gemini-first + spend caps. RUMA 403. Probe via OpenVault `/api/probe`. No keys |
| `netie_control/nas_health.py` | Wave C2 read-only NAS health. Allowlisted hosts/ports (`:8800` `:8310` `:8311` `:8320` `:5000/health` `:8020/health`). GET only. Never restarts `:5000` or `:8020` |
| `netie_control/routers/ops_health.py` | Wave C2 HTTP. Admin bearer + AccessGuard. `GET/PUT /api/ops/llm-policies`, `POST /api/ops/llm-probe`, `GET /api/ops/nas-health`, `GET /ops/health` |
| `AGENTS.md` | Seating contract for Cursor, Claude Code, Grok Bot. Same clause as CLAUDE.md operator desk |
| `netie_control/sources.py` | Read-only readers. Every one returns real data or an explicit unreachable marker. Writes nothing. `shared_read` coalesces board (10s TTL), gate, pads, coordinate, ops, fleet, pickup, claims, runtime, and every loopback peer probe; reused readings carry `age_s`. Shared reads are per process: run one uvicorn worker, or each worker scans on its own |
| `netie_control/render.py` | The operator page plus `public_board_page` for GitHub Pages. An unreachable source renders its reason, never an empty panel. Live hops use `readingJson` so HTTP 404 cannot paint as a quiet reading |
| `netie_control/imprint.py` | Build imprint. `python -m netie_control.imprint <sha>` writes `_imprint.json` at build time. `/healthz` `build` and the footer show it; unimprinted is stated |
| `netie_control/publish_board.py` | CI writer for Pages HTML. Display only. Not SoT. Control still does not assign |
| `netie_control/static/control.css` | Operator chrome. Unread live-dot is warn (`is-unread`). Guaca/Rakazo tokens, Gastown live-dots, original layout |
| `tests/test_control_stays_plane_4.py` | The constitution as tests - 405s, no key material, no desktop launcher, unknown never renders green. Talk live is `/crew/wakes`. `crew-bind` never greens. Sidecar `:8023` JSON health. |

## Reads (all read-only)

| Source | Path | Via |
|---|---|---|
| Cortex internals | `GET {NETIE_CORTEX_URL}/health` + `/api/engine/activity` + `/health/features` + `/cortex/constructor/ontology` in one pool (`CORTEX_WAIT_S` 1.5s). Default Cortex URL is `:8011`. Ontology 401 without a viewer key is gated, not unread. P1 parked. Hung health does not stack a second wait | urllib, loopback only |
| OpenVault liveness | `GET {NETIE_OPENVAULT_URL}/api/healthz`, `/api/usage?limit=1`, `/api/providers/free`, `/api/ship/targets` in parallel (`OPENVAULT_USAGE_WAIT_S` 1.5s). Slim keeps summary counts, register help, ship tabs/openship_effective/HT1. Drops ledger rows, repo lists, adapter paths, and live_public_url. `priced` stays false. Control does not pick a route or publish | urllib, loopback only |
| Spaceship host | `Internal/Agents/SHIP_SPACESHIP.md` | file read. Public facts only. No FTP password. Agents reopen Hosting Manager |
| Crew conveyor | `GET {NETIE_CREW_URL}/v1/belt` and `/crew/belt` (1.5s each). Also Control `GET /v1/belt` | urllib, loopback only. Display. No handoff POST |
| Crew laptop tools | `GET {NETIE_CREW_URL}/crew/health` (1.5s, same as belt). Slim keeps `engine_ok`. Coordinate skips this probe | urllib, loopback only. MCP name/armed/running + engine ping. Does not arm or start Cortex |
| Crew talk | `GET {NETIE_CREW_URL}/crew/wakes` (1.5s). HTML GET `/` is not enough (hung fork still serves it). GET `/` and GET `/v1/coordinate` run talk in the same pool as other peers. Coordinate still skips `/crew/health`. Wake rows (kind/state/note) paint on the coordinate panel | urllib, loopback only. Engine converse. Does not copy Crew composer |
| Sidecar host | `GET {NETIE_SIDECAR_URL}/health` then `/healthz` (1.5s, JSON). HTML GET `/` is not enough. Control `GET /v1/sidecar` | urllib, loopback only. Engine host `:8023`. Does not start or bind |
| Sidecar catalogs | Control `GET /v1/plans` `/v1/prompts` `/v1/fetch` (ids/titles). GET `/` defers them so first paint stays fast. Fetch is loopback only | urllib. Display. Control does not run a plan |
| Launchers | Control `GET /v1/launchers` lists name, cwd, argv. P-CTL-2 does not execute | declared. Click does nothing |
| Skill chest | `GET {NETIE_KB_URL}/healthz` (default `:8030`, KB_WAIT_S 1.5s). Search and in-panel item show use the same cap. Hits stay on the desk | urllib, loopback only. Counts, not a runner |
| Estate gate | `D:\Netie\Internal\Agents\estate_gate.py` (also `E:\Netie` / `NETIE_ROOT`) | subprocess, live, never cached. Desk paints first; live verdict is `GET /v1/gate` |
| Claims board | `D:\Netie\Internal\Agents\CLAIMS.json` plus `snapshots/latest.json` titles | file read. `GET /v1/fleet` who/where/what. RUNNING/SEATED heads are occupied. One writer per unused branch. Display only |
| Runtime view | `D:\Netie\Internal\Agents\RUNTIME.md` | file read, parsed; stale named |
| Claude pads | `claude agents --json` | subprocess, list only, timeout 4s. GET / and coordinate poll defer this. Live list is `GET /v1/pads`. Hung CLI named unread. Does not start Claude |
| Desktop surfaces | process snapshot for Cursor / Claude / Grok Bot | present/absent only. Never start or kill |
| Epic/ticket board | GitHub | `gh search issues --owner Netie-AI` (allow/deny regex) plus completed/PRs/Actions. Live list `GET /v1/board`. `GET /v1/ops` 15s poll. Public Pages hourly at `https://netie-ai.github.io/netie-control/`. Pickup overlay 1.5s. Truncation named. Control does not assign |
| Live agent feed | Crew + DMS | Control `GET /api/agent-feed` and SSE `/api/agent-feed/stream`. Origins from `NETIE_CREW_URL` / `NETIE_DMS_URL` (loopback always). Fixed paths. Query never picks a host. Unread source is a named badge, never green. Control does not approve |

## Does not exist yet

Cortex dedicated refusal/manifest GET (P-CTL-1 remainder; activity.governance is
on the page), launcher execution (P-CTL-2), Crew converse
*inside* Control (P-CTL-3; charter still display-and-launch; belt JSON is shipped).
Disk GET / puts Cortex + OpenVault in `#hero` (not collapsed details).
Disk contract `before_seating` lists pickup, board, fleet, you, coordinate.
`GET /v1/board` is owner-wide gh search. `GET /v1/ops` 15s poll is the shared
live board. Issue #5 stays OPEN (P-CTL-2 launchers still unwired).
Control does not spawn PRD/Epic/Ticket agents and does not hand out vault
credentials - those stay Cortex Crew and OpenVault. See `PARKING_LOT.md`.
