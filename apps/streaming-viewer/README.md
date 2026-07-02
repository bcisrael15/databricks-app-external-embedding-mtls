# Streaming Viewer — embedding test app

A minimal Databricks App used to validate real-time data embedding for the
external-embedding / mTLS approach. It renders three panels side by side so you
can compare refresh behavior:

1. **API-driven** — React polls `/api/live`, which queries a streaming table via
   the SQL Statement Execution API using the app's own service-principal
   credentials. Near-real-time (seconds), no page reload.
2. **Embedded AI/BI dashboard** — via the `@databricks/aibi-client` SDK. Updates
   on its published/scheduled refresh; the running iframe reflects new data per
   the dashboard's refresh schedule.
3. **Manual iframe + `autoRefreshMinuteInterval`** — a hand-built iframe (token in
   the URL hash) that tests whether the dashboard app honors an auto-refresh
   query param without a page reload. *Note: this param may depend on a preview
   feature being enabled on the workspace.*

## Key finding: `external_viewer_id` is required for external embeds

The `/api/dashboard-token` endpoint mints the embed token with an
`external_viewer_id` (and `external_value`). **Without it**, an embedded
dashboard falls back to expecting an interactive Databricks browser session and
shows "Failed to load dashboard. Please try again." — even though the SDK loads
successfully and no network call errors. This is the single most important
detail for embedding dashboards into a non-interactive external context.

## Layout

```
apps/streaming-viewer/
├── app.py            # FastAPI: /api/live, /api/config, /api/dashboard-token + static
├── app.yaml          # Databricks App config (fill in the env placeholders)
├── requirements.txt  # fastapi, uvicorn, databricks-sdk, requests
├── generator.py      # streaming data generator notebook (set your table)
└── static/index.html # React frontend (via CDN, no build step)
```

## Setup

1. Create a `<catalog>.<schema>.live_events` table:
   ```sql
   CREATE TABLE <catalog>.<schema>.live_events (
     event_id BIGINT GENERATED ALWAYS AS IDENTITY,
     event_time TIMESTAMP, machine_id STRING, metric_value DOUBLE
   ) USING DELTA;
   ```
2. Run `generator.py` as a job to stream rows.
3. Build an AI/BI dashboard on the table and publish it with embedded credentials.
4. Fill in the `app.yaml` env placeholders (warehouse id, table, dashboard id,
   workspace id).
5. Grant the app's service principal: `CAN_USE` on the warehouse, `SELECT` on
   the table, and `CAN_RUN` on the dashboard.
6. Deploy: `databricks apps deploy streaming-viewer --source-code-path <path>`.

## Refresh cadence (what this app was built to measure)

- **API-driven panel**: freshness bounded only by the client poll interval
  (seconds). Best fit for unattended screens that must update without interaction.
- **Embedded dashboard**: refreshes on the dashboard's schedule; a plain browser
  reload re-reads the same cached snapshot, so the *schedule* is what advances
  the data, not the reload.
