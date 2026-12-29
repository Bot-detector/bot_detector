import pytest
from bot_detector.clickhouse import heat_6h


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
    error = await heat_6h.promote_slots(client, [0, 3600])
    assert error is None
    sql = client.queries[-1]
    assert "INSERT INTO analytics.heat_6h" in sql
    # completeness per bucket on the same read, every tile carried over
    assert "uniqExact(slot) OVER (PARTITION BY bucket) AS bucket_slots" in sql
    assert "WHERE bucket_slots = 6" in sql
    assert "HAVING" not in sql
    assert "max(_ver) AS slot_ver" in sql
    assert "max(slot_ver) OVER (PARTITION BY bucket) AS _src_ver" in sql
    assert "FROM analytics.heat_1h FINAL" in sql
    assert "toStartOfInterval(slot, INTERVAL 6 HOUR, 'UTC') AS bucket" in sql
    assert "fromUnixTimestamp(3600)" in sql


@pytest.mark.asyncio
async def test_reads_target_the_table() -> None:
    client = RecordingClient()
    await heat_6h.slot_versions(client)
    assert "FROM analytics.heat_6h FINAL GROUP BY slot" in client.queries[-1]
    await heat_6h.bucket_src_ver(client)
    assert "toUInt64(max(_src_ver))" in client.queries[-1]
    assert "FROM analytics.heat_6h FINAL GROUP BY slot" in client.queries[-1]
