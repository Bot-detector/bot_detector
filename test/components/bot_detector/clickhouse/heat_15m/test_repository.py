import pytest
from bot_detector.clickhouse import heat_15m


class RecordingClient:
    """Captures the SQL the repository sends; returns canned responses."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def execute(self, sql: str) -> Exception | None:
        self.queries.append(sql)
        return None

    async def scalar(self, sql: str) -> str | None | Exception:
        self.queries.append(sql)
        return None

    async def rows(self, sql: str) -> list[list[str]] | Exception:
        self.queries.append(sql)
        return []


@pytest.mark.asyncio
async def test_promote_slots_recomputes_whole_slots() -> None:
    client = RecordingClient()
    error = await heat_15m.promote_slots(client, [900, 0])
    assert error is None
    sql = client.queries[-1]
    assert "INSERT INTO analytics.heat_15m" in sql
    # the slot-set predicate recomputes every listed slot from all of its
    # reports -- never a partial range -- so a rerun replaces, never mixes
    assert (
        "toStartOfInterval(reported_at, INTERVAL 15 MINUTE, 'UTC') "
        "IN (fromUnixTimestamp(0), fromUnixTimestamp(900))" in sql
    )
    assert "count() AS reports" in sql
    assert "uniqExactState(reported_id)" in sql


@pytest.mark.asyncio
async def test_reads_target_the_table() -> None:
    client = RecordingClient()
    await heat_15m.watermark(client)
    assert "toUnixTimestamp(max(slot))" in client.queries[-1]
    assert "FROM analytics.heat_15m" in client.queries[-1]
    await heat_15m.slot_versions(client, 100, 200)
    sql = client.queries[-1]
    assert "toUnixTimestamp(slot), toUInt64(max(_ver))" in sql
    assert "slot >= fromUnixTimestamp(100)" in sql
    assert "slot < fromUnixTimestamp(200)" in sql
    await heat_15m.slot_versions(client)
    assert "WHERE slot >=" not in client.queries[-1]
    await heat_15m.slot_ingest(client, 100, 200)
    sql = client.queries[-1]
    assert "max(toUnixTimestamp(ingested_at))" in sql
    assert "reported_at >= fromUnixTimestamp(100)" in sql
    assert "reported_at < fromUnixTimestamp(200)" in sql
