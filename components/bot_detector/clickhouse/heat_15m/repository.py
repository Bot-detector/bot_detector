from bot_detector.clickhouse.client import ClickHouseClient

TABLE = "analytics.heat_15m"

# raw-layer insert: recompute the given 15m slots whole. The slot-set
# predicate selects every report whose slot is listed, so a slot is always
# recomputed from all of its reports -- never partially -- and re-running
# REPLACES the slot's rows (ReplacingMergeTree keeps the newest _ver).
_PROMOTE_SLOTS = """
INSERT INTO analytics.heat_15m
(slot, z, x, y, rx, ry, reports, players, _ver)
SELECT
    toStartOfInterval(reported_at, INTERVAL 15 MINUTE, 'UTC') AS slot,
    z,
    x,
    y,
    intDiv(x, 64) AS rx,
    intDiv(y, 64) AS ry,
    count() AS reports,
    uniqExactState(reported_id) AS players,
    toUInt64(toUnixTimestamp64Milli(now64(3))) AS _ver
FROM analytics.report_events
WHERE toStartOfInterval(reported_at, INTERVAL 15 MINUTE, 'UTC') IN ({slots})
GROUP BY slot, z, x, y, rx, ry
SETTINGS max_threads = 2, max_memory_usage = 1500000000
""".strip()

_WATERMARK = (
    "SELECT if(count() = 0, NULL, toUnixTimestamp(max(slot))) "
    "FROM analytics.heat_15m FORMAT TSV"
)

_SLOT_VERSIONS = (
    "SELECT toUnixTimestamp(slot), toUInt64(max(_ver)), toUInt64(sum(reports)) "
    "FROM analytics.heat_15m FINAL{where} GROUP BY slot FORMAT TSV"
)

_SLOT_INGEST = (
    "SELECT toUnixTimestamp(toStartOfInterval(reported_at, INTERVAL 15 MINUTE,"
    " 'UTC')) AS slot, "
    "max(toUnixTimestamp(ingested_at)) "
    "FROM analytics.report_events "
    "WHERE reported_at >= fromUnixTimestamp({start})"
    " AND reported_at < fromUnixTimestamp({end}) "
    "GROUP BY slot FORMAT TSV"
)


def _slot_list(slots: list[int]) -> str:
    return ", ".join(f"fromUnixTimestamp({slot})" for slot in sorted(slots))


async def promote_slots(client: ClickHouseClient, slots: list[int]) -> Exception | None:
    """Recompute exactly the given slots from report_events."""
    return await client.execute(_PROMOTE_SLOTS.format(slots=_slot_list(slots)))


async def watermark(client: ClickHouseClient) -> str | None | Exception:
    """Highest promoted slot start (epoch seconds); NULL when untouched."""
    return await client.scalar(_WATERMARK)


async def slot_versions(
    client: ClickHouseClient, start: int | None = None, end: int | None = None
) -> list[list[str]] | Exception:
    """(slot, _ver, reports) triples -- promotion version and deduplicated
    report count per promoted slot.

    FINAL is required for the count: a re-promoted slot exists in two
    versions until background merges collapse it, and the sum must count
    each report once. max(_ver) is the surviving row's version. [start,
    end) bounds the scan when given.
    """
    where = ""
    if start is not None:
        where = (
            f" WHERE slot >= fromUnixTimestamp({start})"
            f" AND slot < fromUnixTimestamp({end})"
        )
    return await client.rows(_SLOT_VERSIONS.format(where=where))


async def slot_ingest(
    client: ClickHouseClient, start: int, end: int
) -> list[list[str]] | Exception:
    """(slot, newest ingested_at) pairs for reports in [start, end).

    ingested_at is second precision; the caller compares it against a
    slot's stored _ver (epoch ms) to detect reports that landed after the
    slot was last promoted.
    """
    return await client.rows(_SLOT_INGEST.format(start=start, end=end))
