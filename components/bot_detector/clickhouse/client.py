import asyncio

import aiohttp


class ClickHouseClient:
    """Minimal async ClickHouse HTTP client.

    The repo's own slice of clickhouse-connect: auth + JSONEachRow inserts.
    Errors come back as values so callers can crash the worker and let the
    process manager retry.
    """

    def __init__(self, url: str, user: str, password: str):
        self._url = url
        self._user = user
        self._password = password
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> "ClickHouseClient":
        if self._session is not None:
            raise RuntimeError("ClickHouseClient re-entered while already active")
        self._session = aiohttp.ClientSession(
            headers={
                "X-ClickHouse-User": self._user,
                "X-ClickHouse-Key": self._password,
            },
            timeout=aiohttp.ClientTimeout(total=60),
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def insert_json_each_row(
        self, table: str, rows: list[bytes]
    ) -> Exception | None:
        """Insert rows and return an error instead of raising.

        wait_end_of_query keeps the response open until ClickHouse has stored
        the part, so callers can commit Kafka offsets only after the insert
        is durable.
        """
        if self._session is None:
            raise RuntimeError("ClickHouseClient used outside its context")
        try:
            async with self._session.post(
                self._url,
                params={
                    "query": f"INSERT INTO {table} FORMAT JSONEachRow",
                    "wait_end_of_query": "1",
                    "async_insert": "0",
                },
                data=b"\n".join(rows),
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    # the body carries the actual cause (type mismatch,
                    # TOO_MANY_PARTS, auth); keep it readable in the restart
                    # loop; errors="replace" keeps non-UTF-8 bodies decodable
                    body = await response.text(errors="replace")
                    return RuntimeError(
                        f"ClickHouse insert failed with HTTP {response.status}: "
                        f"{body[:200]}"
                    )
                await response.read()
        # timeouts are not ClientError subclasses; CancelledError must propagate
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            return err
        return None
