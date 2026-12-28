-- Heatmap slot cascade: four tables promoted by the job_heat_rollup CronJob.
-- Port of the PoC heat cascade onto this schema: reports carry the floor id in
-- z (0-3; out-of-range plugin floors map to 0 at ingest), so the rollups key
-- on z alone. Keep in sync with database/clickhouse/heatmap.sql in
-- bot-detector-k8s. Runs once on first container start
-- (docker-entrypoint-initdb.d). On volumes that predate this file, apply by
-- hand — see _infra/_clickhouse/README.md for the migration recipe.
--
-- Chain: job promotes closed report_events slots into heat_15m, then merges
-- heat_15m -> heat_1h -> heat_6h -> heat_24h with uniqExactMergeState. Exact
-- distinct-player counts survive every hop; report counts are exact because
-- each slot is recomputed whole and re-promotion REPLACES (ReplacingMergeTree
-- _ver), never adds. Slots must fully close before promotion (completeness
-- margin lives in the job); the 2h public-visibility delay is enforced by the
-- reading application, not here. rx/ry = 64-tile region coords, so viewport
-- filters prune the primary key. Layers use the default storage policy
-- (local SSD). x/y are validated >= 0 at ingest (ReportEvent bounds), so the
-- derived rx/ry are always non-negative.

CREATE TABLE IF NOT EXISTS analytics.heat_15m
(
    slot    DateTime,                              -- slot start, UTC
    z       UInt8,                                 -- floor id (0-3)
    x       Int32,
    y       Int32,
    rx      UInt16,                                -- intDiv(x, 64)
    ry      UInt16,                                -- intDiv(y, 64)
    reports UInt64,
    players AggregateFunction(uniqExact, UInt32),  -- distinct reported players
    _ver    UInt64                                 -- promotion version
)
ENGINE = ReplacingMergeTree(_ver)
PARTITION BY toYYYYMMDD(slot)
ORDER BY (slot, z, rx, ry, x, y)
TTL slot + INTERVAL 12 HOUR DELETE
SETTINGS index_granularity = 1024, ttl_only_drop_parts = 1;

CREATE TABLE IF NOT EXISTS analytics.heat_1h
(
    slot     DateTime,                              -- slot start, UTC
    z        UInt8,
    x        Int32,
    y        Int32,
    rx       UInt16,
    ry       UInt16,
    reports  UInt64,
    players  AggregateFunction(uniqExact, UInt32),
    _ver     UInt64,                                -- promotion version
    _src_ver UInt64                                 -- max parent _ver consumed
)
ENGINE = ReplacingMergeTree(_ver)
PARTITION BY toYYYYMMDD(slot)
ORDER BY (slot, z, rx, ry, x, y)
TTL slot + INTERVAL 7 DAY DELETE
SETTINGS index_granularity = 1024, ttl_only_drop_parts = 1;

CREATE TABLE IF NOT EXISTS analytics.heat_6h
(
    slot     DateTime,                              -- slot start, UTC
    z        UInt8,
    x        Int32,
    y        Int32,
    rx       UInt16,
    ry       UInt16,
    reports  UInt64,
    players  AggregateFunction(uniqExact, UInt32),
    _ver     UInt64,                                -- promotion version
    _src_ver UInt64                                 -- max parent _ver consumed
)
ENGINE = ReplacingMergeTree(_ver)
PARTITION BY toYYYYMMDD(slot)
ORDER BY (slot, z, rx, ry, x, y)
TTL slot + INTERVAL 7 DAY DELETE
SETTINGS index_granularity = 1024, ttl_only_drop_parts = 1;

-- heat_24h serves the 24h/7d/30d map windows (40d retention covers the 30d
-- window plus boundary slop)
CREATE TABLE IF NOT EXISTS analytics.heat_24h
(
    slot     DateTime,                              -- slot start, UTC
    z        UInt8,
    x        Int32,
    y        Int32,
    rx       UInt16,
    ry       UInt16,
    reports  UInt64,
    players  AggregateFunction(uniqExact, UInt32),
    _ver     UInt64,                                -- promotion version
    _src_ver UInt64                                 -- max parent _ver consumed
)
ENGINE = ReplacingMergeTree(_ver)
PARTITION BY toYYYYMMDD(slot)
ORDER BY (slot, z, rx, ry, x, y)
TTL slot + INTERVAL 40 DAY DELETE
SETTINGS index_granularity = 1024, ttl_only_drop_parts = 1;
