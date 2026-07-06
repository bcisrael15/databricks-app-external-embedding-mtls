"""
OBO diagnostic app: reports exactly which identity Databricks resolves for an
incoming request. Used to answer: when an app has On-Behalf-Of-User (OBO)
authorization enabled and is accessed by a SERVICE PRINCIPAL (no interactive
user), what identity do data calls run as?

Endpoints:
  /whoami       - the decisive test. Reports:
                    - whether the OBO user-token header is present
                    - the identity resolved from the app's OWN SP creds
                    - the identity resolved from the forwarded USER token (if any)
  /headers      - dumps auth-relevant request headers (redacted) for inspection
  /             - human-readable summary page
"""

import os

import requests
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, HTMLResponse

app = FastAPI(title="OBO whoami")

# OBO forwards the end-user's access token in this header (per Databricks docs).
OBO_HEADER = "x-forwarded-access-token"

WORKSPACE_HOST = os.environ.get("DATABRICKS_HOST", "")
if WORKSPACE_HOST and not WORKSPACE_HOST.startswith("http"):
    WORKSPACE_HOST = f"https://{WORKSPACE_HOST}"


def _whoami_with_token(token: str):
    """Call the SCIM Me endpoint with a bearer token; return the resolved identity."""
    if not token:
        return {"resolved": None, "note": "no token provided"}
    try:
        r = requests.get(
            f"{WORKSPACE_HOST}/api/2.0/preview/scim/v2/Me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        if r.status_code != 200:
            return {"resolved": None, "status": r.status_code, "body": r.text[:200]}
        d = r.json()
        return {
            "resolved": d.get("userName") or d.get("displayName"),
            "id": d.get("id"),
            "type": "service-principal" if (d.get("userName", "").count("-") >= 4) else "user-or-sp",
        }
    except Exception as exc:  # noqa: BLE001
        return {"resolved": None, "error": str(exc)}


def _app_sp_token():
    """Mint / read the app's OWN service-principal token from injected creds."""
    cid = os.environ.get("DATABRICKS_CLIENT_ID")
    csec = os.environ.get("DATABRICKS_CLIENT_SECRET")
    if not (cid and csec and WORKSPACE_HOST):
        return None
    try:
        r = requests.post(
            f"{WORKSPACE_HOST}/oidc/v1/token",
            auth=(cid, csec),
            data={"grant_type": "client_credentials", "scope": "all-apis"},
            timeout=15,
        )
        return r.json().get("access_token") if r.status_code == 200 else None
    except Exception:  # noqa: BLE001
        return None


@app.get("/whoami")
def whoami(request: Request):
    user_token = request.headers.get(OBO_HEADER)
    app_token = _app_sp_token()
    return JSONResponse({
        "obo_header_present": bool(user_token),
        "obo_header_name": OBO_HEADER,
        "identity_from_forwarded_user_token": _whoami_with_token(user_token) if user_token else "no user token forwarded",
        "identity_from_app_service_principal": _whoami_with_token(app_token) if app_token else "app SP creds not available",
        "app_client_id_env": os.environ.get("DATABRICKS_CLIENT_ID", "<not set>"),
    })


def _run_query(token: str, warehouse_id: str, statement: str):
    """Run a SQL statement with a given bearer token; report success + who ran it."""
    if not token:
        return {"ok": False, "note": "no token"}
    try:
        r = requests.post(
            f"{WORKSPACE_HOST}/api/2.0/sql/statements",
            headers={"Authorization": f"Bearer {token}"},
            json={"warehouse_id": warehouse_id, "statement": statement, "wait_timeout": "30s"},
            timeout=40,
        )
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        state = body.get("status", {}).get("state")
        err = body.get("status", {}).get("error", {}).get("message")
        data = body.get("result", {}).get("data_array")
        return {"http": r.status_code, "state": state, "error": err, "data": data}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


@app.get("/query")
def query(request: Request):
    """Run the SAME query as (a) the app's own SP and (b) the forwarded caller
    token, so we can compare whether OBO lets the forwarded identity query data
    and whose permissions Databricks enforces.

    Pass ?warehouse_id=...&statement=... or rely on env defaults.
    """
    warehouse_id = request.query_params.get("warehouse_id") or os.environ.get("WAREHOUSE_ID", "")
    statement = request.query_params.get("statement") or "SELECT current_user() AS whoami, current_timestamp() AS ts"

    user_token = request.headers.get(OBO_HEADER)
    app_token = _app_sp_token()

    return JSONResponse({
        "warehouse_id": warehouse_id,
        "statement": statement,
        "as_forwarded_caller_token": _run_query(user_token, warehouse_id, statement) if user_token else "no forwarded token",
        "as_app_service_principal": _run_query(app_token, warehouse_id, statement) if app_token else "app SP creds unavailable",
    })


@app.get("/headers")
def headers(request: Request):
    redacted = {}
    for k, v in request.headers.items():
        kl = k.lower()
        if "token" in kl or "authorization" in kl or "cookie" in kl:
            redacted[k] = f"<present, len {len(v)}>"
        else:
            redacted[k] = v
    return JSONResponse({"headers": redacted})


def _panel(title, subtitle, identity, result):
    """Render one side's result as a success table or an error box."""
    http = result.get("http")
    state = result.get("state")
    err = result.get("error")
    data = result.get("data")

    if state == "SUCCEEDED" and data is not None:
        rows_html = "".join(
            "<tr>" + "".join(f"<td>{(c if c is not None else '')}</td>" for c in row) + "</tr>"
            for row in data
        )
        inner = f"""
          <div class="ok">✅ Success — {len(data)} rows</div>
          <div class="tablewrap"><table>{rows_html}</table></div>
        """
    else:
        detail = err or (f"HTTP {http} — Forbidden" if http == 403 else f"HTTP {http}")
        inner = f"""
          <div class="err">
            <div class="err-title">❌ Query failed</div>
            <div>HTTP <code>{http}</code> · state <code>{state}</code></div>
            <pre>{detail}</pre>
          </div>
        """
    return f"""
      <div class="panel">
        <h3>{title}</h3>
        <div class="who">runs as: <code>{identity or 'n/a'}</code></div>
        <div class="sub">{subtitle}</div>
        {inner}
      </div>
    """


@app.get("/")
def index(request: Request):
    """Two side-by-side views of the SAME query:
      LEFT  = executed as the app's own service principal
      RIGHT = executed as the forwarded caller identity (x-forwarded-access-token)
    Compare how each reacts as OBO scopes / grants change.
    """
    warehouse_id = request.query_params.get("warehouse_id") or os.environ.get("WAREHOUSE_ID", "")
    statement = request.query_params.get("statement") or os.environ.get(
        "DEMO_QUERY", "SELECT * FROM <catalog>.<schema>.<table> LIMIT 20"
    )

    # LEFT: app service principal
    app_token = _app_sp_token()
    app_ident = _whoami_with_token(app_token) if app_token else {"resolved": None}
    app_identity = app_ident.get("resolved") if isinstance(app_ident, dict) else app_ident
    app_result = _run_query(app_token, warehouse_id, statement) if app_token else {"http": None, "error": "app SP creds unavailable"}

    # RIGHT: forwarded caller identity
    fwd_token = request.headers.get(OBO_HEADER)
    fwd_ident = _whoami_with_token(fwd_token) if fwd_token else {"resolved": None}
    fwd_identity = fwd_ident.get("resolved") if isinstance(fwd_ident, dict) else None
    fwd_result = _run_query(fwd_token, warehouse_id, statement) if fwd_token else {"http": None, "error": "no forwarded token (x-forwarded-access-token absent)"}

    left = _panel("Left — App Service Principal", "app's own injected identity", app_identity, app_result)
    right = _panel("Right — Forwarded Caller", "x-forwarded-access-token", fwd_identity, fwd_result)

    tbl = statement.split("FROM")[-1].strip()[:70] if "FROM" in statement.upper() else statement[:70]
    return HTMLResponse(f"""
    <html><head><meta charset="utf-8"><style>
      body {{ font-family:system-ui; margin:32px; color:#1a1a1a }}
      h2 {{ margin-bottom:4px }}
      .meta {{ color:#666; font-size:13px; margin-bottom:20px }}
      .cols {{ display:flex; gap:20px; align-items:flex-start }}
      .panel {{ flex:1; border:1px solid #ddd; border-radius:10px; padding:16px; min-width:0 }}
      .panel h3 {{ margin:0 0 6px }}
      .who {{ font-size:13px; color:#333; margin-bottom:2px }}
      .sub {{ font-size:12px; color:#888; margin-bottom:12px }}
      .ok {{ background:#e8f5e9; border:1px solid #43a047; color:#1b5e20; padding:10px 14px; border-radius:8px; margin-bottom:12px; font-weight:600 }}
      .err {{ background:#fdecea; border:1px solid #e53935; color:#b71c1c; padding:14px; border-radius:8px }}
      .err-title {{ font-weight:700; margin-bottom:8px }}
      .err pre {{ background:#fff; padding:10px; border-radius:6px; overflow:auto; white-space:pre-wrap; margin-top:8px; font-size:12px }}
      .tablewrap {{ overflow:auto; max-height:520px }}
      table {{ border-collapse:collapse; width:100%; font-size:12px }}
      td {{ border:1px solid #eee; padding:5px 8px; white-space:nowrap }}
      tr:nth-child(even) {{ background:#fafafa }}
      code {{ background:#f0f0f0; padding:1px 5px; border-radius:4px }}
    </style></head><body>
      <h2>OBO Query Viewer — two identities, same query</h2>
      <div class="meta">Query: <code>{tbl}</code> &nbsp;|&nbsp; refresh the page after changing OBO scopes or grants</div>
      <div class="cols">{left}{right}</div>
    </body></html>
    """)
