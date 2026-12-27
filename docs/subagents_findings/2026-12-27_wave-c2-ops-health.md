# Wave C2 LLM policy + NAS health

Keywords: wave c2, llm policy, spend cap, guest-trial, RUMA, NAS health, SSRF, OpenVault probe
Main idea: Owner-only Control surfaces for OpenVault routing policy/spend caps
and read-only NAS `:8800` health. OpenVault stays the only vault and the only
runtime router. RUMA is HTTP 403. Control never restarts `:5000` or `:8020`.

## Expected vs actual

- Expected: dedicated modules, no edits to CRM / feed / chat / C1. Actual: new
  `llm_policy.py`, `nas_health.py`, `routers/ops_health.py`; app.py + nav only.
- Expected: guest-trial cannot burn Claude. Actual: gemini-first, cap 429,
  paid-route 403.
- Expected: SSRF closed. Actual: allowlisted hosts/ports, no query-picked URL,
  3xx not followed.

PREFLIGHT on this topic: MISS (no prior C2 finding). Wave B1 `llm_routing.py`
is display-only gateway readiness, not policy/caps.
