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

    async def execute(self, sql: str) -> Exception | None:
        """Run a statement (INSERT SELECT / DDL) and return an error instead
        of raising. The statement is POSTed as the request body, so query
        length is not limited by the URL. A long per-request timeout covers
        the raw-layer backfill scan (hour-scale ranges through uniqExactState
        on a 1-CPU node) that would blow the session's 60s default.
        """
        if self._session is None:
            return RuntimeError("ClickHouseClient used outside its context")
        try:
            async with self._session.post(
                self._url,
                params={"wait_end_of_query": "1"},
                data=sql,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=900),
            ) as response:
                if response.status != 200:
                    body = await response.text(errors="replace")
                    return RuntimeError(
                        f"ClickHouse query failed with HTTP {response.status}: "
                        f"{body[:200]}"
                    )
                await response.read()
        # timeouts are not ClientError subclasses; CancelledError must propagate
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            return err
        return None

    async def scalar(self, sql: str) -> str | None | Exception:
        """Single-cell query: the first field of the first row, TSV-encoded.

        The caller must pass a query that yields exactly one row and column
        (e.g. a scalar aggregate). An empty response or \\N means NULL. Errors
        come back as values so callers can treat a failed promotion like any
        other error.
        """
        if self._session is None:
            return RuntimeError("ClickHouseClient used outside its context")
        try:
            async with self._session.post(
                self._url,
                params={"default_format": "TSV"},
                data=sql,
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    body = await response.text(errors="replace")
                    return RuntimeError(
                        f"ClickHouse scalar failed with HTTP {response.status}: "
                        f"{body[:200]}"
                    )
                text = await response.text(errors="replace")
        # timeouts are not ClientError subclasses; CancelledError must propagate
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            return err
        lines = text.strip().splitlines()
        if not lines or lines[0] in ("", "\\N"):
            return None
        return lines[0].split("\t")[0]

    async def rows(self, sql: str) -> list[list[str]] | Exception:
        """Multirow query: every row as its list of TSV fields.

        For (slot, version)-style pair reads where the service compares
        columns in Python. An empty response means no rows. Errors come
        back as values so callers can treat a failed read like any other
        error.
        """
        if self._session is None:
            return RuntimeError("ClickHouseClient used outside its context")
        try:
            async with self._session.post(
                self._url,
                params={"default_format": "TSV"},
                data=sql,
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    body = await response.text(errors="replace")
                    return RuntimeError(
                        f"ClickHouse query failed with HTTP {response.status}: "
                        f"{body[:200]}"
                    )
                text = await response.text(errors="replace")
        # timeouts are not ClientError subclasses; CancelledError must propagate
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            return err
        raw_rows = text.strip().splitlines()
        if not raw_rows or raw_rows[0] == "":
            return []
        return [row.split("\t") for row in raw_rows if row and row != "\\N"]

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
