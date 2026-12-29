import pytest
from bot_detector.clickhouse import heat_1h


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
async def test_promote_publishes_complete_buckets_and_records_source_version() -> None:
    client = RecordingClient()
    error = await heat_1h.promote_slots(client, [0, 900, 1800, 2700])
    assert error is None
    sql = client.queries[-1]
    assert "INSERT INTO analytics.heat_1h" in sql
    # completeness is decided per bucket on the same read that computes the
    # aggregates, and every tile of a complete bucket is carried over. A
    # per-tile HAVING would silently drop sparse tiles.
    assert "uniqExact(slot) OVER (PARTITION BY bucket) AS bucket_slots" in sql
    assert "WHERE bucket_slots = 4" in sql
    assert "HAVING" not in sql
    # the consumed parent revision is recorded per bucket
    assert "max(_ver) AS slot_ver" in sql
    assert "max(slot_ver) OVER (PARTITION BY bucket) AS _src_ver" in sql
    assert "_src_ver" in sql.split("SELECT", 1)[1].split("FROM", 1)[0]
    assert "FROM analytics.heat_15m FINAL" in sql
    assert "fromUnixTimestamp(2700)" in sql


@pytest.mark.asyncio
async def test_reads_target_the_table() -> None:
    client = RecordingClient()
    await heat_1h.slot_versions(client)
    assert (
        "toUnixTimestamp(slot), toUInt64(max(_ver)), toUInt64(sum(reports))"
        in client.queries[-1]
    )
    assert "FROM analytics.heat_1h FINAL GROUP BY slot" in client.queries[-1]
    await heat_1h.bucket_src_ver(client)
    assert "toUInt64(max(_src_ver))" in client.queries[-1]
    assert "FROM analytics.heat_1h FINAL GROUP BY slot" in client.queries[-1]
