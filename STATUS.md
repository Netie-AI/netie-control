# STATUS.md - Netie Control

**Last updated:** 2026-12-27
**Remote:** public https://github.com/Netie-AI/netie-control
**Plane:** 4 - operator shell

## Direct interact

```powershell
python -m uvicorn netie_control.app:app --port 8040   # then http://127.0.0.1:8040
python -m pytest D:\NetieControl\tests -q
```

## Shipped / verified

| ID | Result |
|----|--------|
| First slice | Gate, RUNTIME, CLAIMS, gh board. 405s. No keys. R-0015. Unknown never green |
| Cortex first page | GET loopback `/health` + activity + features in one pool (1.5s). Hero with OpenVault. Hung unread named |
| OpenVault liveness | GET `/api/healthz` + `/api/usage` in parallel (1.5s). Display only. `priced=false` |
| Crew conveyor | Display-only `/v1/belt`. Converse stays Crew. Hung `:8020` falls through to `:8023` |
| CI | `ci.yml` ruff+pytest + `wheel` (build, clean install, boot, CSS + 405 probe). `board.yml` regex + hourly Pages. `supply-chain.yml` lock + OSV + gitleaks + Dockerfile USER |
| Fleet / YOU | CLAIMS kanban + pads + RUNTIME. YOU HITL. HT1/HT2 HUMAN_STOP. `GET /v1/you` |
| Pickup | Unseated CLAIMS first. Org board overlay 1.5s. No silent 40-cap. Display only |
| Coordinate | Invoke map. `crew-bind` never green. Talk = `/crew/wakes`. Sidecar `:8023` |
| Display GETs | `/v1/plans` `/v1/prompts` `/v1/fetch` `/v1/sidecar` `/v1/launchers` `/v1/ops` (15s poll) |
| Gh board | Owner-wide `gh search` + regex. Slices: open/completed/PRs/Actions. Pages hourly |
| Contract | `AGENTS.md` + `GET /v1/contract`. before_seating includes `/v1/board`. No assign POST |
| Estate gate | Desk paints first. Live verdict `GET /v1/gate`. UNKNOWN until then |
| Build imprint | `/healthz` `build` = wheel imprint / git checkout (+dirty) / unimprinted. CI asserts exact commit |
| Shared reads | N tabs = 1 gh scan (10s TTL) / 1 gate run / 1 CLAIMS read. `age_s` named. Unread never kept. Load test: 40 tabs = 4 gh calls |
| Image (1.1) | `Dockerfile` 2-stage, digest-pinned, UID/GID 1200. CI `image-smoke` builds + smokes, hardened too. Not published (1.2) |
| Access guard (3.1) | Cloudflare Access JWT check, default OFF. On only with both `CF_ACCESS_*` env. Not enabled anywhere |
| Read auth | Beyond loopback: read/admin/agent bearer. Direct `127.0.0.1` open. Proxied peers fail closed |
| HTTP | gzip (GET / 72 KB -> 17 KB). `/` `/admin` `/chat` `/devices` `/ops/health` `/v1/*` `/api/*` `Cache-Control: no-store` |
| Wave B1 | Admin CRM `/admin` (bearer). LLM routing display. OpenVault sole vault. AirGPT is a user tile |
| Wave B2 feed | `GET /api/agent-feed` + SSE. Crew/DMS allowlist. Redact. Partial + unread badges. No approve |
| Wave B3 chat | `/chat` + `/api/chat/*`. Shared room, SSE, `/context` bundle. 405s hold |
| Wave C1 devices | `/devices` + `/v1/devices*`. Owner approve/reject NAS and MSI PC. Crew confirms. :5000/:8020 restart refused |
| Wave C2 | Owner LLM policies + spend caps. RUMA 403. NAS `:8800` health GET. Never mutates `:5000`/`:8020` |

## Open next

| ID | Work |
|----|------|
| **NEEDS-YOU** | Lift `dms#61` in `FLEET.md`. PR MERGED. Gate still HOLD_MISSING |
| **NEEDS-YOU** | Bind live `:8020` to `python -m CortexOS.crew` from `D:\Cortex` (R-0015) |
| **NEEDS-YOU** | Point **work.netie.ai** at this box, then `/healthz` |
| **NEEDS-YOU** | Answer **F36** and **F45**. YOU steps 2 and 3 link them |
| Not built | Launchers unwired (P-CTL-2). Issue #5 stays OPEN |
| Charter | Crew converse inside Control still needs NETIE.md display-launch-converse |

## What this does NOT claim

Not an engine, vault, router, or third orchestrator. Four routes still 405.
not Paperclip React. Not a Crew composer copy. Goal stays open.
