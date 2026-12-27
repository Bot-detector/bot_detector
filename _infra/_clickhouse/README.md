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
