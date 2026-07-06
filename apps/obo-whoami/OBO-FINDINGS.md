# OBO + mTLS reverse proxy — findings

Notes from testing whether a Databricks App, fronted by the mTLS reverse proxy,
can enforce **per-device data access** using On-Behalf-Of (OBO) authorization —
and whether each device cert can map to its own service principal.

## The question

The mTLS proxy authenticates each device as a **service principal** (the client
cert is the device identity; the proxy mints an SP token and injects it). Can
different devices/SPs see **different data, enforced by Databricks** (not by app
code)? What role does OBO play, and can each cert use a distinct SP?

## Setup

- App: `obo-whoami` — a FastAPI diagnostic app reachable through the mTLS proxy.
  It renders two side-by-side panels running the SAME query, one as each of two
  identities, so success (green table) vs failure (red error) is visible.
- Two identities per request:
  - **App SP** — the app's own injected identity (`DATABRICKS_CLIENT_ID/SECRET`
    auto-provided to every Databricks App).
  - **Forwarded caller SP** — the proxy's SP, delivered to the app in the
    `x-forwarded-access-token` header.
- Test table lives in a catalog/schema the caller SP may or may not be granted on.

## How the app queries "as" an identity

There is no "query on behalf of" flag — it is simply **which bearer token the
app puts on the request**:

```python
# read the forwarded caller identity that Databricks injected (OBO)
user_token = request.headers.get("x-forwarded-access-token")
...
# run SQL AS that identity — Databricks enforces its UC grants
requests.post(f"{host}/api/2.0/sql/statements",
              headers={"Authorization": f"Bearer {user_token}"}, ...)
```

The app also mints its own app-SP token (`client_credentials` with the injected
`DATABRICKS_CLIENT_ID/SECRET`) and can query as that instead. The app chooses
per call. **This is the crux: OBO only matters if the app actually uses the
forwarded token for its data calls.** An app hardcoded to its own SP ignores the
caller identity entirely.

## Key findings

### 1. The caller's token is forwarded even when OBO is OFF
Databricks Apps always pass the authenticated caller's identity to the app
(`x-forwarded-access-token`, plus `x-forwarded-email` / `-user` /
`-preferred-username`). With OBO off, that token can **prove identity** (resolves
via `/scim/v2/Me`) but is **not scoped for downstream APIs** — a SQL call with it
returns **HTTP 403** (blocked at the scope layer, before becoming a statement).

"OBO off" ≠ "no forwarded token." It means "identity-only token, no scope."

### 2. OBO's purpose = grant the forwarded token real scope
Enabling **User authorization → add `sql` scope** (in the Databricks UI, not
app.yaml) upgrades the forwarded token so it can call the SQL API. After
enabling, the request is **accepted (HTTP 200)** instead of 403.

### 3. Databricks enforces the CALLER SP's Unity Catalog grants
With the `sql` scope on, the query runs **as the forwarded caller SP**
(`current_user()` returns that SP), and Databricks enforces **that SP's** grants:
- Caller SP without the grant → `HTTP 200` + `state FAILED` +
  `INSUFFICIENT_PERMISSIONS: User does not have USE SCHEMA on '<schema>'`.
- Grant the caller SP `USE SCHEMA` + `SELECT` → query **succeeds**, rows render.

Real, platform-enforced, per-caller access control — not app-side filtering.

### The two failure modes are distinct (important when explaining the model)
| State | Result | Meaning |
|---|---|---|
| OBO scope OFF | `HTTP 403`, no SQL error | token can't reach the SQL API (no scope) |
| OBO ON, no grant | `HTTP 200`, `INSUFFICIENT_PERMISSIONS` | scope OK; UC denies the caller SP |
| OBO ON, granted | `HTTP 200`, rows | caller SP authorized → data returns |

### 4. One service principal per device cert
The proxy can map each cert Subject DN to its **own** SP credentials
(`MTLS_SUBJECT_TO_SP_JSON`), so each device authenticates to Databricks as a
distinct identity. Verified end-to-end: two certs → two SPs → same app → the
granted SP's query succeeds while the ungranted SP's identical query is denied
with `INSUFFICIENT_PERMISSIONS`. Same app, same query, different data — decided
purely by which certificate the device presents.

## What this means for the deployment pattern

**mTLS cert → unique SP → OBO** gives per-device, Databricks-enforced data access:
different device certs → different SPs → different UC-enforced views of the same
app. This is the "one SP per RLS domain" model (like AI/BI dashboard embedding)
achieved for Apps, and stronger than app-code filtering because Databricks
enforces it. Requirements:
- The app must be coded to use `x-forwarded-access-token` for data calls.
- OBO must be enabled on the app with the scopes the app needs (e.g. `sql`).
- Each SP needs `CAN_USE` on the app (front door) plus its intended UC grants.

## Caveats / unknowns

- **Undocumented for SP callers.** Databricks OBO docs describe interactive
  *users*; the SP-caller behavior above is empirically observed, not
  contractually guaranteed. It could change.
- **Not verified in GovCloud.** Apps are available there, but re-run this spike
  before relying on the SP-caller + OBO behavior.
- **Scopes tested = `sql` only.** Dashboard-embed scopes (for an app embedding a
  dashboard on behalf of the caller) were not verified through this path.
- **Dev-server / secret handling.** Multiple SP secrets in the proxy `.env` is
  fine for testing; production needs a secret store and a WSGI server.
