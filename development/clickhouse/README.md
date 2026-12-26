# development clickhouse

Standalone ClickHouse for developing against `analytics.report_events`
without the k8s stack.

    docker compose -f development/clickhouse/docker-compose.yml up -d

HTTP on `localhost:8123`, native protocol on 9000 inside the compose
network. Default user, no password. Dev only.

## layout

- `docker-compose.yml` — single service, named volume, init script mounted
- `storage.xml` — dev variant of the k8s `ssd_then_s3` policy: hot/cold
  volumes on local disks instead of S3; volume and policy names match so
  the DDL is unchanged
- `initdb/01_analytics.sql` — `report_events` DDL. Keep in sync with
  `database/clickhouse/reports.sql` in bot-detector-k8s

## index strategy

- bloom filters on `reported_id`, `reporting_id`, `region_id` and the
  equipment slots: equality lookups only (`=`, `IN`). They prune granules
  for raw queries and filtered aggregations alike; they do nothing for
  unfiltered `GROUP BY` rollups
- `region_id` is also the second column of `ORDER BY (reported_at,
  region_id)`: time-scoped heatmaps and drill-downs prune through the
  primary key, the bloom filter only pays off on region-only lookups
  without a time bound
- no minmax on `equip_ge_value`: the minmax index does not support
  `Nullable` columns. Make the column non-Nullable first if range filters
  on GE value become a workload
