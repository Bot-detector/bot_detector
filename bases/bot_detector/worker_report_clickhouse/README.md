# ClickHouse report worker

The `worker_report_clickhouse` project packages this base as
`quay.io/bot_detector/report-worker-ch`. The process reads `reports.to_insert`
via the event queue component, validates report versions, and uses the
clickhouse component for both transport and rows: `ClickHouseClient` posts
JSONEachRow batches over HTTP (errors as values) and `ReportEvent` bounds each
row by the `analytics.report_events` columns. ClickHouse handles storage and
S3 credentials.

Configure `BOOTSTRAP_SERVERS`, `CLICKHOUSE_URL` and `CLICKHOUSE_PASSWORD`.
Defaults are `CLICKHOUSE_USER=default`, `MAX_BATCH_SIZE=10000`,
`MAX_INTERVAL_MS=5000` (minimum 100) and `METRICS_PORT=8000`. Records with
out-of-range values (beyond the ClickHouse column widths) are dropped like
unsupported versions.

The consumer commits offsets after successful inserts. Failed batches stay
uncommitted for replay on restart. Republishing them would also replay them
into the MySQL worker. See [local setup and delivery guarantees](../../../_infra/_clickhouse/README.md#live-reports).
