from unittest.mock import AsyncMock, MagicMock

import orjson
import pytest
from bot_detector.clickhouse import ClickHouseClient
from bot_detector.clickhouse.report import REPORT_EVENTS_TABLE
from bot_detector.event_queue.structs import ReportsToInsertStruct
from bot_detector.structs._metadata import MetaData
from bot_detector.structs.reports import Equipment, ParsedDetection
from bot_detector.worker_report_clickhouse.main import ClickHouseSettings, consume_batch
from pydantic import HttpUrl, SecretStr, ValidationError


@pytest.fixture
def settings() -> ClickHouseSettings:
    return ClickHouseSettings(
        CLICKHOUSE_URL=HttpUrl("http://clickhouse:8123"),
        CLICKHOUSE_PASSWORD=SecretStr("local"),
    )


def message(ts: int, version: int = 1) -> ReportsToInsertStruct:
    return ReportsToInsertStruct(
        metadata=MetaData(version=version, source="test"),
        report=ParsedDetection(
            ts=ts,
            reporter_id=10,
            reported_id=12,
            region_id=100_000,
            x_coord=123,
            y_coord=456,
            z_coord=2,
            world_number=320,
            manual_detect=1,
            on_members_world=1,
            on_pvp_world=0,
            equipment=Equipment.model_validate({"equip_head_id": 42000}),
            equip_ge_value=150,
        ),
    )


@pytest.fixture
def client() -> MagicMock:
    client = MagicMock(spec=ClickHouseClient)
    client.insert_json_each_row = AsyncMock(return_value=None)
    return client


def test_settings_reject_sub_100ms_intervals() -> None:
    kwargs = {
        "CLICKHOUSE_URL": HttpUrl("http://clickhouse:8123"),
        "CLICKHOUSE_PASSWORD": SecretStr("local"),
    }
    assert ClickHouseSettings(MAX_INTERVAL_MS=100, **kwargs).MAX_INTERVAL_MS == 100
    with pytest.raises(ValidationError):
        ClickHouseSettings(MAX_INTERVAL_MS=99, **kwargs)


@pytest.mark.asyncio
async def test_mixed_batch_sends_supported_rows_in_one_insert(
    settings: ClickHouseSettings,
    client: MagicMock,
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [
        message(1700000000),
        message(1, version=2),
        message(1700000001),
    ]
    queue.commit.return_value = None
    await consume_batch(queue, client, settings)
    client.insert_json_each_row.assert_awaited_once()
    request = client.insert_json_each_row.await_args
    assert request.kwargs["table"] == REPORT_EVENTS_TABLE
    rows = request.kwargs["rows"]
    assert [orjson.loads(row)["reported_at"] for row in rows] == [
        1700000000,
        1700000001,
    ]


@pytest.mark.asyncio
async def test_insert_error_stops_worker_without_commit(
    settings: ClickHouseSettings,
    client: MagicMock,
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [message(1700000000)]
    client.insert_json_each_row.return_value = RuntimeError("insert failed")
    with pytest.raises(RuntimeError, match="insert failed"):
        await consume_batch(queue, client, settings)
    queue.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_commit_error_stops_worker(settings: ClickHouseSettings) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [message(1700000000)]
    queue.commit.return_value = RuntimeError("commit failed")
    client = MagicMock(spec=ClickHouseClient)
    client.insert_json_each_row = AsyncMock(return_value=None)
    with pytest.raises(RuntimeError, match="commit failed"):
        await consume_batch(queue, client, settings)
    client.insert_json_each_row.assert_awaited_once()


@pytest.mark.asyncio
async def test_out_of_range_records_are_dropped_and_committed(
    settings: ClickHouseSettings,
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [
        message(1700000000),
        message(1700000001),
    ]
    queue.get_many.return_value[1].report.ts = 2**32 * 1000
    queue.commit.return_value = None
    client = MagicMock(spec=ClickHouseClient)
    client.insert_json_each_row = AsyncMock(return_value=None)
    await consume_batch(queue, client, settings)
    rows = client.insert_json_each_row.await_args.kwargs["rows"]
    assert len(rows) == 1
    queue.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_empty_poll_can_advance_past_invalid_records(
    settings: ClickHouseSettings,
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = []
    queue.commit.return_value = None
    client = MagicMock(spec=ClickHouseClient)
    client.insert_json_each_row = AsyncMock(return_value=None)
    await consume_batch(queue, client, settings)
    client.insert_json_each_row.assert_not_awaited()
    queue.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_unsupported_version_advances_without_insert(
    settings: ClickHouseSettings,
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [message(1, version=2)]
    queue.commit.return_value = None
    client = MagicMock(spec=ClickHouseClient)
    client.insert_json_each_row = AsyncMock(return_value=None)
    await consume_batch(queue, client, settings)
    client.insert_json_each_row.assert_not_awaited()
    queue.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_fetch_does_not_commit(settings: ClickHouseSettings) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = RuntimeError("fetch failed")
    with pytest.raises(RuntimeError, match="fetch failed"):
        await consume_batch(queue, MagicMock(spec=ClickHouseClient), settings)
    queue.commit.assert_not_awaited()
