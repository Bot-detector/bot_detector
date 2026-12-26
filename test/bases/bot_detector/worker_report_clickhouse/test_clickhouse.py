import asyncio
from unittest.mock import AsyncMock, MagicMock

import orjson
import pytest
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
    client = MagicMock()
    response = client.post.return_value.__aenter__.return_value
    response.status = 200
    response.read = AsyncMock(return_value=b"")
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
async def test_mixed_batch_sends_supported_rows_in_one_synchronous_insert(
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
    client.post.assert_called_once()
    request = client.post.call_args
    assert request.args == (str(settings.CLICKHOUSE_URL),)
    rows = request.kwargs["data"].splitlines()
    assert [orjson.loads(row)["reported_at"] for row in rows] == [
        1700000000,
        1700000001,
    ]


@pytest.mark.asyncio
async def test_commit_waits_for_complete_response(
    settings: ClickHouseSettings, client: MagicMock
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [message(1700000000)]
    response = client.post.return_value.__aenter__.return_value
    queue.commit.side_effect = lambda: response.read.assert_awaited_once()
    await consume_batch(queue, client, settings)
    queue.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.TimeoutError, asyncio.CancelledError])
async def test_interrupted_response_leaves_batch_for_replay(
    settings: ClickHouseSettings, client: MagicMock, error: type[BaseException]
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [message(1700000000)]
    client.post.return_value.__aenter__.return_value.read.side_effect = error
    with pytest.raises(error):
        await consume_batch(queue, client, settings)
    queue.commit.assert_not_awaited()
    queue.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_commit_error_stops_worker_without_republishing(
    settings: ClickHouseSettings, client: MagicMock
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [message(1700000000)]
    queue.commit.return_value = RuntimeError("commit failed")
    with pytest.raises(RuntimeError, match="commit failed"):
        await consume_batch(queue, client, settings)
    client.post.assert_called_once()
    queue.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_poll_can_advance_past_invalid_records(
    settings: ClickHouseSettings,
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = []
    queue.commit.return_value = None
    client = MagicMock()
    await consume_batch(queue, client, settings)
    client.post.assert_not_called()
    queue.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_insert_leaves_offsets_uncommitted(
    settings: ClickHouseSettings,
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [message(1700000000)]
    client = MagicMock()
    response = client.post.return_value.__aenter__.return_value
    response.status = 503
    response.text = AsyncMock(return_value="Too many parts")
    with pytest.raises(RuntimeError, match="503"):
        await consume_batch(queue, client, settings)
    queue.commit.assert_not_awaited()
    queue.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_out_of_range_records_are_dropped_and_committed(
    settings: ClickHouseSettings,
    client: MagicMock,
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [
        message(1700000000),
        message(1700000001),
    ]
    queue.get_many.return_value[1].report.world_number = 2**16
    queue.commit.return_value = None
    await consume_batch(queue, client, settings)
    rows = client.post.call_args.kwargs["data"].splitlines()
    assert len(rows) == 1
    queue.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_unsupported_version_advances_without_insert(
    settings: ClickHouseSettings,
) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = [message(1, version=2)]
    queue.commit.return_value = None
    client = MagicMock()
    await consume_batch(queue, client, settings)
    client.post.assert_not_called()
    queue.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_fetch_does_not_commit(settings: ClickHouseSettings) -> None:
    queue = AsyncMock()
    queue.get_many.return_value = RuntimeError("fetch failed")
    with pytest.raises(RuntimeError, match="fetch failed"):
        await consume_batch(queue, MagicMock(), settings)
    queue.commit.assert_not_awaited()
