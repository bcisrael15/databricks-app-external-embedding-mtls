"""
Minimal Databricks App: two-panel streaming viewer.

Panel 1: embeds the AI/BI dashboard (client-side, via the aibi-client SDK).
Panel 2: API-driven — React polls /api/live, which queries the live_events
         table through the SQL Statement Execution API using the app's own
         (service-principal) credentials.

Serves a single static index.html (React via CDN, no build step).
"""

import os

from databricks.sdk import WorkspaceClient
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="Streaming Viewer")

# Configured via app.yaml env (see app.yaml for placeholders).
WAREHOUSE_ID = os.environ.get("WAREHOUSE_ID", "")
TABLE = os.environ.get("EVENTS_TABLE", "<catalog>.<schema>.live_events")

# In a deployed Databricks App, WorkspaceClient() picks up the app's injected
# service-principal credentials automatically.
_w = WorkspaceClient()


@app.get("/api/config")
def config():
    """Expose non-secret config the frontend needs to embed the dashboard."""
    host = os.environ.get("DATABRICKS_HOST", "")
    if host and not host.startswith("http"):
        host = f"https://{host}"
    return {
        "workspace_url": host,
        "workspace_id": os.environ.get("DATABRICKS_WORKSPACE_ID", ""),
        "dashboard_id": os.environ.get("DASHBOARD_ID", ""),
    }


@app.get("/api/dashboard-token")
def dashboard_token():
    """Mint a dashboard embed token via the app's SP credentials (3-step flow)."""
    import urllib.parse
    dashboard_id = os.environ.get("DASHBOARD_ID", "")
    host = os.environ.get("DATABRICKS_HOST", "")
    if host and not host.startswith("http"):
        host = f"https://{host}"

    # Step 1: the app's SP token (already available via the SDK config).
    sp_token = _w.config.authenticate()["Authorization"].replace("Bearer ", "")

    # Step 2: token info for the dashboard. external_viewer_id is REQUIRED for a
    # true external embed — without it the embedded dashboard falls back to
    # expecting a Databricks browser session and shows "Failed to load dashboard".
    import requests
    viewer_id = os.environ.get("EMBED_VIEWER_ID", "unattended-device")
    viewer_value = os.environ.get("EMBED_VIEWER_VALUE", "streaming-demo")
    info = requests.get(
        f"{host}/api/2.0/lakeview/dashboards/{dashboard_id}/published/tokeninfo"
        f"?external_viewer_id={urllib.parse.quote(viewer_id)}"
        f"&external_value={urllib.parse.quote(viewer_value)}",
        headers={"Authorization": f"Bearer {sp_token}"},
        timeout=30,
    )
    if info.status_code != 200:
        return JSONResponse({"error": f"tokeninfo failed: {info.status_code} {info.text}"}, status_code=500)
    params = info.json()
    auth_details = params.pop("authorization_details", None)

    # Step 3: scoped token. Uses the SP client credentials from the app env.
    cid = os.environ.get("DATABRICKS_CLIENT_ID")
    csec = os.environ.get("DATABRICKS_CLIENT_SECRET")
    params.update({"grant_type": "client_credentials",
                   "authorization_details": __import__("json").dumps(auth_details)})
    scoped = requests.post(
        f"{host}/oidc/v1/token",
        auth=(cid, csec) if cid and csec else None,
        data=urllib.parse.urlencode(params),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=30,
    )
    if scoped.status_code != 200:
        return JSONResponse({"error": f"scoped token failed: {scoped.status_code} {scoped.text}"}, status_code=500)
    return {"embed_token": scoped.json()["access_token"]}


@app.get("/api/live")
def live():
    """Query the streaming table for latest values + recency."""
    stmt = f"""
        SELECT
          count(*) AS total_events,
          max(event_time) AS latest_event,
          timestampdiff(SECOND, max(event_time), current_timestamp()) AS seconds_since_last
        FROM {TABLE}
    """
    resp = _w.statement_execution.execute_statement(
        warehouse_id=WAREHOUSE_ID, statement=stmt, wait_timeout="30s"
    )
    row = resp.result.data_array[0] if resp.result and resp.result.data_array else [None, None, None]

    recent_stmt = f"""
        SELECT event_time, machine_id, round(metric_value, 2) AS metric_value
        FROM {TABLE}
        ORDER BY event_time DESC
        LIMIT 8
    """
    recent = _w.statement_execution.execute_statement(
        warehouse_id=WAREHOUSE_ID, statement=recent_stmt, wait_timeout="30s"
    )
    rows = recent.result.data_array if recent.result and recent.result.data_array else []

    return JSONResponse({
        "total_events": row[0],
        "latest_event": row[1],
        "seconds_since_last": row[2],
        "recent": [
            {"event_time": r[0], "machine_id": r[1], "metric_value": r[2]}
            for r in rows
        ],
    })


# Serve the SPA (index.html + any static assets) at the root.
app.mount("/", StaticFiles(directory="static", html=True), name="static")
