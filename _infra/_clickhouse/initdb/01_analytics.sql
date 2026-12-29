-- Dev DDL for analytics.report_events; keep in sync with
-- database/clickhouse/reports.sql in bot-detector-k8s.
-- Runs once on first container start (docker-entrypoint-initdb.d).

CREATE DATABASE IF NOT EXISTS analytics;

-- Plain MergeTree, not ReplacingMergeTree: Kafka redelivery duplicates are
-- acceptable; dedupe at query time via uniqExact/argMax.
CREATE TABLE IF NOT EXISTS analytics.report_events
(
    ingested_at DateTime MATERIALIZED now(),
    reported_at      DateTime,
    reporting_id     UInt32,
    reported_id      UInt32,
    region_id        UInt32,
    x                Int32,
    y                Int32,
    z                Int32,
    world_number     UInt16,
    on_members_world UInt8,
    on_pvp_world     UInt8,
    manual_detect    UInt8,
    equip_head_id    Nullable(UInt32),
    equip_amulet_id  Nullable(UInt32),
    equip_torso_id   Nullable(UInt32),
    equip_legs_id    Nullable(UInt32),
    equip_boots_id   Nullable(UInt32),
    equip_cape_id    Nullable(UInt32),
    equip_hands_id   Nullable(UInt32),
    equip_weapon_id  Nullable(UInt32),
    equip_shield_id  Nullable(UInt32),
    equip_ge_value   Nullable(Int64),
    INDEX idx_reported reported_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_reporting reporting_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_head equip_head_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_amulet equip_amulet_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_torso equip_torso_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_legs equip_legs_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_boots equip_boots_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_cape equip_cape_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_hands equip_hands_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_weapon equip_weapon_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_shield equip_shield_id TYPE bloom_filter GRANULARITY 4,
    INDEX idx_region region_id TYPE bloom_filter GRANULARITY 4
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(reported_at)
ORDER BY (reported_at, region_id)
TTL ingested_at + INTERVAL 1 HOUR TO VOLUME 'cold',
    reported_at + INTERVAL 90 DAY DELETE
SETTINGS storage_policy = 'ssd_then_s3';
