import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import orjson
import pytest
from bot_detector.clickhouse.report import encode_report, insert_report_events
from bot_detector.structs import ParsedDetection


@pytest.fixture
def report() -> ParsedDetection:
    return ParsedDetection.model_validate(
        {
            "ts": 1_700_000_000,
            "reporter_id": 10,
            "reported_id": 12,
            "region_id": 100_000,
            "x_coord": 123,
            "y_coord": 456,
            "z_coord": 2,
            "world_number": 320,
            "manual_detect": 1,
            "on_members_world": 1,
            "on_pvp_world": 0,
            "equipment": {"equip_head_id": 42000, "equip_weapon_id": 0},
            "equip_ge_value": 150,
        }
    )


@pytest.fixture
def client() -> MagicMock:
    client = MagicMock()
    response = client.post.return_value.__aenter__.return_value
    response.status = 200
    response.read = AsyncMock(return_value=b"")
    return client


def test_report_matches_insertable_columns(report: ParsedDetection) -> None:
    assert orjson.loads(encode_report(report)) == {
        "reported_at": 1_700_000_000,
        "reporting_id": 10,
        "reported_id": 12,
        "region_id": 100_000,
        "x": 123,
        "y": 456,
        "z": 2,
        "world_number": 320,
        "manual_detect": 1,
        "on_members_world": 1,
        "on_pvp_world": 0,
        "equip_head_id": 42000,
        "equip_amulet_id": None,
        "equip_torso_id": None,
        "equip_legs_id": None,
        "equip_boots_id": None,
        "equip_cape_id": None,
        "equip_hands_id": None,
        "equip_weapon_id": 0,
        "equip_shield_id": None,
        "equip_ge_value": 150,
    }


@pytest.mark.parametrize("ts", [1_700_000_000, 1_700_000_000_999])
def test_event_time_is_epoch_seconds(report: ParsedDetection, ts: int) -> None:
    report.ts = ts
    assert orjson.loads(encode_report(report))["reported_at"] == 1_700_000_000


@pytest.mark.parametrize(("z", "expected_z"), [(0, 0), (3, 3), (4, 0)])
def test_z_matches_archive_mapping(
    report: ParsedDetection, z: int, expected_z: int
) -> None:
    report.z_coord = z
    row = orjson.loads(encode_report(report))
    assert row["z"] == expected_z


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("world_number", 2**16),
        ("region_id", -1),
        ("reporter_id", 2**32),
        ("x_coord", 2**31),
        ("equip_ge_value", 2**63),
        ("ts", 2**32 * 1000),
        ("ts", -1000),
    ],
)
def test_encode_drops_out_of_range_scalars(
    report: ParsedDetection, field: str, value: int
) -> None:
    setattr(report, field, value)
    assert encode_report(report) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("region_id", 2**32 - 1),
        ("world_number", 2**16 - 1),
        ("x_coord", 2**31 - 1),
        ("equip_ge_value", -(2**63) + 1),
        ("equip_ge_value", 2**63 - 1),
        ("ts", 2**32 - 1),
    ],
)
def test_encode_accepts_column_boundaries(
    report: ParsedDetection, field: str, value: int
) -> None:
    setattr(report, field, value)
    assert encode_report(report) is not None


def test_encode_drops_out_of_range_equipment_id(report: ParsedDetection) -> None:
    report.equipment.equip_head_id = 2**32
    assert encode_report(report) is None


@pytest.mark.asyncio
async def test_insert_returns_timeouts_as_values(client: MagicMock) -> None:
    response = client.post.return_value.__aenter__.return_value
    response.read.side_effect = asyncio.TimeoutError
    error = await insert_report_events(client, "http://clickhouse:8123", [b"{}"])
    assert isinstance(error, asyncio.TimeoutError)


@pytest.mark.asyncio
async def test_insert_propagates_cancellation(client: MagicMock) -> None:
    response = client.post.return_value.__aenter__.return_value
    response.read.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await insert_report_events(client, "http://clickhouse:8123", [b"{}"])


@pytest.mark.asyncio
async def test_insert_posts_rows_as_one_json_each_row_batch(
    client: MagicMock,
) -> None:
    error = await insert_report_events(
        client, "http://clickhouse:8123", [b'{"a": 1}', b'{"b": 2}']
    )
    assert error is None
    request = client.post.call_args
    assert request.args == ("http://clickhouse:8123",)
    assert request.kwargs["params"] == {
        "query": "INSERT INTO analytics.report_events FORMAT JSONEachRow",
        "wait_end_of_query": "1",
        "async_insert": "0",
    }
    assert request.kwargs["data"] == b'{"a": 1}\n{"b": 2}'
    response = client.post.return_value.__aenter__.return_value
    response.read.assert_awaited_once()


@pytest.mark.asyncio
async def test_insert_returns_error_on_bad_status(client: MagicMock) -> None:
    response = client.post.return_value.__aenter__.return_value
    response.status = 503
    response.text = AsyncMock(return_value="Too many parts")
    error = await insert_report_events(client, "http://clickhouse:8123", [b"{}"])
    assert isinstance(error, RuntimeError)
    assert "503" in str(error)
    assert "Too many parts" in str(error)
    response.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_insert_returns_transport_errors_as_values(client: MagicMock) -> None:
    client.post.side_effect = aiohttp.ClientError("connection reset")
    error = await insert_report_events(client, "http://clickhouse:8123", [b"{}"])
    assert isinstance(error, aiohttp.ClientError)
