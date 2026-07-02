# Databricks notebook source
# Streaming data generator for the embedding demo: inserts a timestamped row
# every ~5s into a Delta table. Run as a Databricks job (serverless works).
# Set TABLE to your own catalog.schema.table before running.
import time
from datetime import datetime

TABLE = "<catalog>.<schema>.live_events"
MACHINES = ["machine-A", "machine-B", "machine-C"]
RUN_SECONDS = 3600  # run up to an hour per invocation

start = time.time()
i = 0
while time.time() - start < RUN_SECONDS:
    m = MACHINES[i % len(MACHINES)]
    spark.sql(f"""
        INSERT INTO {TABLE} (event_time, machine_id, metric_value)
        SELECT current_timestamp(), '{m}', rand()*100
    """)
    i += 1
    print(f"[{datetime.utcnow().isoformat()}] inserted row {i} for {m}")
    time.sleep(5)
print(f"Done: inserted {i} rows")
