# Wave B1 Admin CRM + LLM routing

Keywords: crm, admin, invite, guest trial, llm routing, OpenVault, AirGPT, custody
Main idea: Admin CRM is a fail-closed Control surface (`/admin`, bearer
`NETIE_CONTROL_ADMIN_TOKEN`). AirGPT stays a user app tile. LLM routing is
display-only through OpenVault; Control never stores keys, never uses RUMA,
never forwards an OpenVault admin credential. Do not create
`netie_control/agent_feed.py` (Wave B2). GET `/` must stay form-free (plane-4
tests). Guest lookup is `GET /v1/invite/{token}` only.

PREFLIGHT on this topic: MISS (no prior CRM/routing finding).
