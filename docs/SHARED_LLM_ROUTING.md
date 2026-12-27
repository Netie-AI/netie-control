# Shared LLM routing - NAS app env/config contract

Wave B1. This is the reusable contract every current and future NAS app follows
so a guest trial user, a customer, and a new app all get LLM calls **without
per-app provider setup**.

Control (`netie-control`) **displays** this contract and gateway readiness. It
does not choose a route, hold provider credentials, or mint OpenVault admin
credentials. `/v1/secrets` `/v1/route` `/v1/goal` `/v1/run` stay 405.

## Chain (out of the box)

Canonical chain: **OpenVault -> Gemini shim / Claude API / Claude shim**.

```
NAS app (AirGPT, DMS, Crew, ad-studio / Space video, Owner Console, guests)
    -> OpenVault unprivileged inference route  {OPENVAULT_URL}/v1/infer
        -> Gemini shim / Claude API / Claude shim
```

OpenVault is the only key vault. Apps never ship with a provider credential
and never read one from disk. Guests on a trial link use the same chain.

## What Control never does

- Store or print provider credentials.
- Use a RUMA credential.
- Pass an OpenVault **admin** credential to DMS, Crew, AirGPT, ad-studio,
  Owner Console, or any guest trial.
- Choose which shim wins (`/v1/route` is 405; FreeRoute owns that).

Apps receive only a **scoped runtime / gateway** credential from OpenVault, or
they call the unprivileged inference route with no credential of their own
when OpenVault binds the caller by network/identity.

## Env every NAS app may set

| Env | Who | Purpose |
|---|---|---|
| `OPENVAULT_URL` | every app | Gateway base. Default on this estate is loopback `:5000`. |
| `OPENVAULT_INFER_PATH` | every app | Default `/v1/infer`. Unprivileged. |
| `OPENVAULT_RUNTIME_TOKEN` | OpenVault mints | Scoped runtime/gateway credential for that app or guest. Not an admin credential. |
| `NETIE_CREW_URL` | Control display | Crew converse. Existing default `http://127.0.0.1:8020`. |
| `NETIE_DMS_URL` | Control display | DMS launch. Unset is a named absence (no invented host). |
| `NETIE_AIRGPT_URL` | Control display | AirGPT user app. Unset is a named absence. |
| `NETIE_AD_STUDIO_URL` | Control display | Space video / ad-studio. Unset is a named absence. |
| `NETIE_OWNER_CONSOLE_URL` | Control display | Owner Console user app. Unset is a named absence. |
| `NETIE_CONTROL_ADMIN_TOKEN` | Control only | Admin CRM bearer. Unset means CRM is **off** (401). Never forwarded to apps. |
| `NETIE_CRM_PATH` | Control only | JSON store for accounts/invites. |

Apps **must not** set provider env such as a Gemini or Claude credential. If
an app finds one, it refuses and tells the operator to use OpenVault.

HT1 and HT2 stay HUMAN_STOP: do not invent public host URLs or prices in this
file or in Control.

## Guest trial users

1. Admin mints a `guest_trial` link on Control `/admin` (DMS and/or Crew).
2. The link is the capability. Lookup is `GET /v1/invite/{token}`.
3. The JSON names destinations. It never includes an OpenVault admin credential
   and never includes a RUMA credential.
4. DMS / Crew then call OpenVault `/v1/infer` like every other app.

## App tiles vs Admin CRM

| Surface | What it is |
|---|---|
| AirGPT | General-purpose **user** app. Not Admin CRM. |
| DMS | User app. Guest trial allowed. |
| Crew | User app / converse. Guest trial allowed. |
| Space video / ad-studio | User app. |
| Owner Console | User app. |
| Admin CRM | Control `/admin`. Accounts, invites, demo links. Not a user tile. |

## Readiness

Control `GET /v1/llm-routing` (admin bearer) probes OpenVault `/api/healthz`
and the shim catalog `/api/providers/free` through the existing loopback
allowlist. A miss is a named unread, never green. Control does not POST to
`/v1/infer`.
