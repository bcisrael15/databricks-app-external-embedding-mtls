# obo-whoami — OBO identity diagnostic app

A minimal Databricks App (FastAPI) used to validate **per-device data access**
through the mTLS reverse proxy: it shows exactly which identity Databricks
resolves for a request, and whether that identity can query data.

Used behind the mTLS proxy, it demonstrates that a device cert → its own service
principal → OBO → Databricks-enforced Unity Catalog access. See
[`OBO-FINDINGS.md`](OBO-FINDINGS.md) for the full writeup.

## What it renders

`GET /` shows two side-by-side panels running the **same** query:

- **Left — App Service Principal:** query run as the app's own injected identity.
- **Right — Forwarded Caller:** query run as the identity in
  `x-forwarded-access-token` (the calling SP, delivered by OBO).

Each panel shows a green result table on success, or a red error box on failure
(distinguishing a scope 403 from a Unity Catalog `INSUFFICIENT_PERMISSIONS`).

## Endpoints

| Path | Purpose |
|------|---------|
| `/` | Two-panel query viewer (app SP vs forwarded caller) |
| `/whoami` | JSON: which identity each token resolves to |
| `/query` | JSON: same query run as each identity, with full status |
| `/headers` | Auth-relevant request headers (secrets redacted) |

## Config (`app.yaml`)

| Env var | Purpose |
|---------|---------|
| `WAREHOUSE_ID` | SQL warehouse used for the query |
| `DEMO_QUERY` | Query the homepage runs (default targets a placeholder table) |

`DATABRICKS_HOST`, `DATABRICKS_CLIENT_ID`, `DATABRICKS_CLIENT_SECRET` are
auto-injected by the Databricks Apps runtime.

## Requirements to see per-device enforcement

1. **Enable OBO** on the app (Databricks UI → app → Edit → User authorization →
   add the `sql` scope).
2. The calling SP(s) need `CAN_USE` on this app (front door).
3. Grant (or deny) each SP the Unity Catalog access you want to demonstrate.
4. Point the mTLS proxy's `MTLS_SUBJECT_TO_SP_JSON` at distinct SPs per cert.

Then load `/` with different device certs (fresh browser session each) and watch
the same query succeed for a granted SP and fail for an ungranted one.
