import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from bot_detector.clickhouse import ClickHouseClient

URL = "http://clickhouse:8123"


@pytest.fixture
def client() -> ClickHouseClient:
    return ClickHouseClient(url=URL, user="default", password="pw")


def mock_session(ch: ClickHouseClient, status: int = 200) -> MagicMock:
    session = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    response.status = status
    response.read = AsyncMock(return_value=b"")
    response.text = AsyncMock(return_value="")
    ch._session = session
    return session


@pytest.mark.asyncio
async def test_rows_returns_every_field_of_every_row(client: ClickHouseClient) -> None:
    session = mock_session(client)
    response = session.post.return_value.__aenter__.return_value
    response.text = AsyncMock(return_value="8640000\t1000\n8640900\t1001\n\\N\n")
    values = await client.rows("SELECT toUnixTimestamp(slot), _ver FROM t")
    assert values == [["8640000", "1000"], ["8640900", "1001"]]
    request = session.post.call_args
    assert request.kwargs["data"] == "SELECT toUnixTimestamp(slot), _ver FROM t"
    assert request.kwargs["params"]["default_format"] == "TSV"


@pytest.mark.asyncio
async def test_rows_empty_response_yields_empty_list(
    client: ClickHouseClient,
) -> None:
    session = mock_session(client)
    response = session.post.return_value.__aenter__.return_value
    response.text = AsyncMock(return_value="")
    values = await client.rows("SELECT toUnixTimestamp(slot), _ver FROM t")
    assert values == []


@pytest.mark.asyncio
async def test_insert_posts_query_and_reads_body(client: ClickHouseClient) -> None:
    session = mock_session(client)
    error = await client.insert_json_each_row(
        "analytics.report_events", [b'{"a": 1}', b'{"b": 2}']
    )
    assert error is None
    request = session.post.call_args
    assert request.args == (URL,)
    assert request.kwargs["params"] == {
        "query": "INSERT INTO analytics.report_events FORMAT JSONEachRow",
        "wait_end_of_query": "1",
        "async_insert": "0",
    }
    assert request.kwargs["data"] == b'{"a": 1}\n{"b": 2}'
    assert request.kwargs["allow_redirects"] is False
    response = session.post.return_value.__aenter__.return_value
    response.read.assert_awaited_once()


@pytest.mark.asyncio
async def test_insert_returns_error_with_body_on_bad_status(
    client: ClickHouseClient,
) -> None:
    session = mock_session(client, status=503)
    response = session.post.return_value.__aenter__.return_value
    response.text = AsyncMock(return_value="Too many parts")
    error = await client.insert_json_each_row("analytics.report_events", [b"{}"])
    assert isinstance(error, RuntimeError)
    assert "503" in str(error)
    assert "Too many parts" in str(error)
    response.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_insert_returns_transport_errors_as_values(
    client: ClickHouseClient,
) -> None:
    session = mock_session(client)
    session.post.side_effect = aiohttp.ClientError("connection reset")
    error = await client.insert_json_each_row("analytics.report_events", [b"{}"])
    assert isinstance(error, aiohttp.ClientError)


@pytest.mark.asyncio
async def test_insert_returns_timeouts_as_values(client: ClickHouseClient) -> None:
    session = mock_session(client)
    response = session.post.return_value.__aenter__.return_value
    response.read.side_effect = asyncio.TimeoutError
    error = await client.insert_json_each_row("analytics.report_events", [b"{}"])
    assert isinstance(error, asyncio.TimeoutError)


@pytest.mark.asyncio
async def test_insert_propagates_cancellation(client: ClickHouseClient) -> None:
    session = mock_session(client)
    response = session.post.return_value.__aenter__.return_value
    response.read.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await client.insert_json_each_row("analytics.report_events", [b"{}"])


@pytest.mark.asyncio
async def test_client_requires_context(client: ClickHouseClient) -> None:
    with pytest.raises(RuntimeError, match="outside its context"):
        await client.insert_json_each_row("analytics.report_events", [b"{}"])


@pytest.mark.asyncio
async def test_client_rejects_reentry() -> None:
    client = ClickHouseClient(url=URL, user="default", password="pw")
    async with client:
        assert client._session is not None
        with pytest.raises(RuntimeError, match="re-entered"):
            async with client:
                pass


@pytest.mark.asyncio
async def test_context_sets_auth_headers_and_closes_session() -> None:
    client = ClickHouseClient(url=URL, user="report_writer", password="pw")
    async with client as entered:
        assert entered is client
        session = client._session
        assert session is not None
        assert session.headers["X-ClickHouse-User"] == "report_writer"
        assert session.headers["X-ClickHouse-Key"] == "pw"
    assert client._session is None
    assert session.closed
