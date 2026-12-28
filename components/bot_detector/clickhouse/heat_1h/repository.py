from bot_detector.clickhouse.client import ClickHouseClient

TABLE = "analytics.heat_1h"

# chained-layer insert: aggregate FINAL parent rows into hour buckets.
# Completeness is decided per bucket on the SAME read that computes the
# aggregates: the window count uniqExact(slot) OVER (PARTITION BY bucket)
# is evaluated on the grouped rows, and the outer WHERE keeps every tile of
# a complete bucket (a tile present in only some parent slots survives).
# The bucket's max parent _ver is stored in _src_ver -- the revision this
# bucket consumed -- so staleness is detected per bucket and unrelated
# promotions can never hide it.
_PROMOTE_SLOTS = """
INSERT INTO analytics.heat_1h
(slot, z, x, y, rx, ry, reports, players, _ver, _src_ver)
SELECT
    bucket,
    z,
    x,
    y,
    rx,
    ry,
    sum(reports) AS reports,
    uniqExactMergeState(players) AS players,
    toUInt64(toUnixTimestamp64Milli(now64(3))) AS _ver,
    _src_ver
FROM
(
    SELECT
        toStartOfHour(slot) AS bucket,
        slot,
        z,
        x,
        y,
        intDiv(x, 64) AS rx,
        intDiv(y, 64) AS ry,
        sum(reports) AS reports,
        uniqExactMergeState(players) AS players,
        max(_ver) AS slot_ver,
        uniqExact(slot) OVER (PARTITION BY bucket) AS bucket_slots,
        max(slot_ver) OVER (PARTITION BY bucket) AS _src_ver
    FROM analytics.heat_15m FINAL
    WHERE slot IN ({slots})
    GROUP BY bucket, slot, z, x, y, rx, ry
)
WHERE bucket_slots = 4
GROUP BY bucket, z, x, y, rx, ry, _src_ver
SETTINGS max_threads = 2, max_memory_usage = 1500000000
""".strip()

_SLOT_VERSIONS = (
    "SELECT toUnixTimestamp(slot), toUInt64(max(_ver)), toUInt64(sum(reports)) "
    "FROM analytics.heat_1h FINAL GROUP BY slot FORMAT TSV"
)

_BUCKET_SRC_VER = (
    "SELECT toUnixTimestamp(slot), toUInt64(max(_src_ver)), toUInt64(sum(reports)) "
    "FROM analytics.heat_1h FINAL GROUP BY slot FORMAT TSV"
)


def _slot_list(slots: list[int]) -> str:
    return ", ".join(f"fromUnixTimestamp({slot})" for slot in sorted(slots))


async def promote_slots(
    client: ClickHouseClient, parent_slots: list[int]
) -> Exception | None:
    """Recompute buckets from the given parent slot starts; only buckets
    whose parent slots are all present in this read are published."""
    return await client.execute(_PROMOTE_SLOTS.format(slots=_slot_list(parent_slots)))


async def slot_versions(client: ClickHouseClient) -> list[list[str]] | Exception:
    """(slot, _ver, reports) triples -- promotion version and deduplicated
    report count per promoted slot."""
    return await client.rows(_SLOT_VERSIONS)


async def bucket_src_ver(client: ClickHouseClient) -> list[list[str]] | Exception:
    """(bucket, _src_ver, reports) triples -- the parent revision each promoted
    bucket last consumed."""
    return await client.rows(_BUCKET_SRC_VER)
