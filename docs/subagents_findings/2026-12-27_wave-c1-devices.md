# Wave C1 governed NAS / MSI PC actions

Keywords: devices, NAS, MSI, Crew confirms, approve, reject, :5000, :8020, owner
Main idea: Owner-only Control surface for NAS and MSI PC. Requests start
`pending_approval`, link to Crew `/crew/confirms/{id}` when `CREW_BASE_URL`
is set, then explicit approve/reject with reason, idempotent double-approve,
immutable audit. Never restart OpenVault `:5000` or live Crew `:8020`. Never
raw shell. Never store credentials. Dedicated `devices.py` /
`devices_routes.py` so CRM, agent feed, and chat stay untouched.

PREFLIGHT on this topic: MISS (no prior devices finding).

Review B1-B6 (2026-12-27): PORT_MUTATE on :5000 and :8020; nested JSON
port walk; NFKC/confusable fold before refusal (403+audit, not 422);
nested cmd/credential 422; SAFE_ID no dots and origin pin refuses :5000;
append-only audit with actor/target_id/action/timestamp/outcome/reason.
