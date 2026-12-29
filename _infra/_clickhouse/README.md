# ClickHouse and RustFS infrastructure

The raw `analytics.report_events` table uses the native MergeTree policy
`ssd_then_s3`. Small parts start
on the local volume. ClickHouse can place an insert or merge directly on S3
when its estimated part size exceeds 100 MiB. Multiple smaller parts can use
more than 100 MiB together.

A background TTL move sends a whole part to S3 once its newest row has been
in ClickHouse for an hour. Merges and background scheduling can extend the
wait for older rows. Retention still uses the original event date. Queries
read both tiers through the same table.

The S3 disk has a separate 10 GiB local cache. Aggregates and S3 metadata stay
on the ClickHouse volume. Use a separate Compose project for each bucket so
metadata stays paired with its objects. The hot volume uses the Docker data
directory, which must be on SSD for SSD performance.

The init scripts apply to fresh volumes only. To inspect
active parts, run

```sql
SELECT table, disk_name, count() AS parts, sum(rows), formatReadableSize(sum(bytes_on_disk))
FROM system.parts
WHERE active AND database = 'analytics' AND table = 'report_events'
GROUP BY table, disk_name;
```

## Local RustFS

Run commands from the repository root. The development stack starts RustFS and
creates the bucket before starting ClickHouse. The `CLICKHOUSE_S3_*` variables
are optional overrides; `docker-compose-dev.yml` defaults them to the local
RustFS instance.

```sh
docker compose -f docker-compose-dev.yml up -d --wait clickhouse
```

## Live reports

The `worker_report_clickhouse` service consumes `reports.to_insert` using
group `report_clickhouse_worker`. On first use it starts at the earliest
retained offset. The MySQL consumer has independent offsets. The commands
below do not run the development seeder, which resets topics. Create the
topic before starting the worker: the broker auto-creates missing topics
with 3 partitions, and `--if-not-exists` does not fix that afterwards.

```sh
docker compose -f docker-compose-dev.yml up -d --wait kafka
docker exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server kafka:9092 \
  --create --if-not-exists --topic reports.to_insert --partitions 4 --replication-factor 1
docker compose -f docker-compose-dev.yml up -d --build worker_report_clickhouse
```

## Heatmap rollups and map UI

`initdb/02_heat_cascade.sql` creates the heatmap slot cascade: `heat_15m`,
`heat_1h`, `heat_6h`, and `heat_24h`. These are plain `ReplacingMergeTree`
tables promoted by the `job_heat_rollup` CronJob -- no materialized views.
The job runs the layers oldest first. Closed `report_events` slots land in
`heat_15m`. Each layer then promotes buckets whose parent slots are all
present. Player states merge at every hop
(`AggregateFunction(uniqExact)` + `uniqExactMergeState`), so
distinct-player counts stay exact end to end. Each insert recomputes whole
slots. A re-promoted slot REPLACES its rows (the `_ver` column), so retries
never double-count reports. The job never promotes a bucket with missing
parent slots. Outage gaps stay visible at every layer instead of hiding
inside a coarser bucket.

| table | slot grain | feeds | serves |
|---|---|---|---|
| `heat_15m` | 15 min | `heat_1h` | 15m window |
| `heat_1h` | 1 hour | `heat_6h` | 1h window |
| `heat_6h` | 6 hours | `heat_24h` | 6h window |
| `heat_24h` | 1 day | -- | 24h / 7d / 30d windows |

Retention (`TTL`): 12h / 7d / 7d / 40d -- each layer keeps enough history for
its child to catch up after an outage, and `heat_24h` covers the 30d window
plus boundary slop. Layers key on `z` (the floor id, 0-3) and on 64-tile
region coords `rx`/`ry`, so viewport filters prune the primary key.

Privacy note: the tables hold a slot as soon as the job promotes it. The
backend enforces the 2h public-visibility rule when it reads data. The
backend clamps every window to end at `now() - 2h`. This pipeline does not
enforce that rule.

Check promotion lag per layer:

```sql
SELECT toStartOfInterval(now(), INTERVAL 15 MINUTE) - max(slot) AS lag
FROM analytics.heat_15m;
```

Init scripts run once, on the first container start. To add the rollups to
an existing volume, apply the file by hand:

```sh
docker compose -f docker-compose-dev.yml exec -T clickhouse \
  clickhouse-client --password clickhouse \
  < _infra/_clickhouse/initdb/02_heat_cascade.sql
```

The job then promotes closed slots on its next run and catches up history
oldest-first, capped per tick.

The map UI (`map/index.html`) is a static page served by the `map` service
on http://localhost:8090. ClickHouse publishes on 127.0.0.1:18123. The
integration test uses this endpoint by default. The pinned port keeps local
builds away from tunnels to remote environments, such as a `kubectl
port-forward` on 8123.

The page does not need that port. It queries ClickHouse through the
`/clickhouse/` proxy of the map service on the compose network. To point
the page at another ClickHouse instead -- for example a production pod
behind `kubectl -n database port-forward svc/clickhouse 8123:8123` -- open

```
http://localhost:8090/?ch=http://localhost:8123&chp=<password>
```

The page reads only slots that closed at least `PROMOTION_MARGIN_SEC`
seconds ago. Keep that constant equal to `PROMOTION_MARGIN_MINUTES` in the
`job_heat_rollup` settings. A larger job margin without the same change
here leaves the smallest windows empty.

The page renders heat cells from the rollup cascade (every window reads its
cascade layer) and per-tile points at zoom >= 2, with filters that fall back
to raw scans.

```sh
docker compose -f docker-compose-dev.yml up -d --wait map
```

The production ClickHouse DDL lives in bot-detector-k8s. Keep the rollups
in sync there before you serve heatmaps from production.

## Repair runbook

The job re-runs late arrivals only within the 4 hour rerun window. Outside
that window, a stale or missing slot needs this repair. Repairs are
slot-aligned. The insert recomputes a whole slot from all of its reports,
so it never replaces a slot with partial counts.

1. Find wrong slots. This query lists slots whose raw report count differs
from the promoted count. It covers missing slots and stale slots. The
bounds expand to whole slots, so edge slots read all of their reports:

```sql
SELECT raw.slot
FROM (
    SELECT toUnixTimestamp(toStartOfInterval(reported_at, INTERVAL 15 MINUTE, 'UTC')) AS slot,
           count() AS raw_reports
    FROM analytics.report_events
    WHERE toStartOfInterval(reported_at, INTERVAL 15 MINUTE, 'UTC')
            >= toStartOfInterval(fromUnixTimestamp({from}), INTERVAL 15 MINUTE, 'UTC')
      AND toStartOfInterval(reported_at, INTERVAL 15 MINUTE, 'UTC')
            < toStartOfInterval(fromUnixTimestamp({to} - 1), INTERVAL 15 MINUTE, 'UTC') + INTERVAL 15 MINUTE
    GROUP BY slot
) AS raw
LEFT JOIN (
    SELECT toUnixTimestamp(slot) AS slot, sum(reports) AS promoted_reports
    FROM analytics.heat_15m FINAL
    WHERE slot >= toStartOfInterval(fromUnixTimestamp({from}), INTERVAL 15 MINUTE, 'UTC')
      AND slot < toStartOfInterval(fromUnixTimestamp({to} - 1), INTERVAL 15 MINUTE, 'UTC') + INTERVAL 15 MINUTE
    GROUP BY slot
) AS promoted ON raw.slot = promoted.slot
WHERE promoted.promoted_reports IS NULL OR promoted.promoted_reports != raw.raw_reports;
```

2. Re-promote exactly the slots from step 1. List every slot in the IN
   list. Run repairs one at a time. Do not run them in parallel with each
   other or with the job:

```sql
INSERT INTO analytics.heat_15m
(slot, z, x, y, rx, ry, reports, players, _ver)
SELECT
    toStartOfInterval(reported_at, INTERVAL 15 MINUTE, 'UTC') AS slot,
    z, x, y, intDiv(x, 64) AS rx, intDiv(y, 64) AS ry,
    count() AS reports,
    uniqExactState(reported_id) AS players,
    toUInt64(toUnixTimestamp64Milli(now64(3))) AS _ver
FROM analytics.report_events
WHERE toStartOfInterval(reported_at, INTERVAL 15 MINUTE, 'UTC') IN (
    fromUnixTimestamp({slot_a}), fromUnixTimestamp({slot_b}) /* ... */)
GROUP BY slot, z, x, y, rx, ry;
```

3. Run the job once. Create a one-off Job from the CronJob and wait for it.
   No manual chained SQL. Each bucket stores the parent revision it
   consumed (`_src_ver`). The repaired slots surface as stale buckets, and
   each layer re-promotes exactly the affected buckets up the chain. The
   automatic refresh runs within the rerun window behind the raw
   watermark. Outside that window, this manual insert feeds the chain only
   while the parent slots still exist under their TTL (12 hours for
   `heat_15m`). Run the repair soon after step 2.

4. Verify. Run the step 1 query again. It must return no rows. Then run
   this downstream check. Its bounds expand to whole hours, so it reads
   every parent quarter of each affected hour. It compares the consumed
   revision AND the report totals. It lists hours missing from `heat_1h`,
   stale against their parents, or holding wrong counts. It must also
   return no rows (adjust grain and tables for `heat_6h` and `heat_24h`):

```sql
SELECT raw.bucket
FROM (
    SELECT toUnixTimestamp(toStartOfHour(slot)) AS bucket,
           toUInt64(max(_ver)) AS parent_ver,
           toUInt64(sum(reports)) AS parent_reports
    FROM analytics.heat_15m FINAL
    WHERE slot >= toStartOfHour(fromUnixTimestamp({from}))
      AND slot < toStartOfHour(fromUnixTimestamp({to} - 1)) + INTERVAL 1 HOUR
    GROUP BY bucket
) AS raw
LEFT JOIN (
    SELECT toUnixTimestamp(slot) AS bucket,
           toUInt64(max(_src_ver)) AS src_ver,
           toUInt64(sum(reports)) AS child_reports
    FROM analytics.heat_1h FINAL
    WHERE slot >= toStartOfHour(fromUnixTimestamp({from}))
      AND slot < toStartOfHour(fromUnixTimestamp({to} - 1)) + INTERVAL 1 HOUR
    GROUP BY bucket
) AS promoted ON raw.bucket = promoted.bucket
WHERE promoted.src_ver IS NULL
   OR promoted.src_ver < raw.parent_ver
   OR promoted.child_reports != raw.parent_reports;
```

Two protections keep a repair from passing this check with stale totals.
Step 2 runs one statement at a time, never in parallel with the job. And
the job also reconciles counts: a bucket whose report count differs from
its parents is re-promoted on the next tick, even when the versions look
current.

Buckets that stay missing or stale have two causes. The parent slots died
under their TTL, or the job did not run: repeat steps 2 and 3. Or the
parent slots have no reports at all. That is the outage itself. No repair
can publish those hours.

## Delivery and retention

Raw reports expire 90 days after `reported_at`, including reports already
moved to S3. The one-hour move threshold uses `ingested_at` independently.

The worker commits after a synchronous insert into ClickHouse, before the
background move to S3. On failure it exits and Compose restarts it. Kafka can
redeliver an acknowledged insert if the offset commit fails, so duplicates are
possible. Unsupported message versions are skipped. Existing tables need
`UInt32` region IDs and `Nullable(UInt32)` equipment IDs before enabling the
worker. Changing the region sorting key requires a table migration.

Check lag from the host with

```sh
docker exec kafka /opt/kafka/bin/kafka-consumer-groups.sh --bootstrap-server kafka:9092 \
  --describe --group report_clickhouse_worker
```
