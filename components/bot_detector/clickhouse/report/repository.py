import aiohttp
import orjson
from bot_detector.structs import ParsedDetection

INSERT_REPORTS_QUERY = "INSERT INTO analytics.report_events FORMAT JSONEachRow"


def encode_report(report: ParsedDetection) -> bytes:
    """Encode a parsed detection as one analytics.report_events JSONEachRow."""
    return orjson.dumps(
        {
            # producers send epoch ms or s; > 10**10 can only be ms
            "reported_at": report.ts // 1000 if report.ts > 10**10 else report.ts,
            "reporting_id": report.reporter_id,
            "reported_id": report.reported_id,
            "region_id": report.region_id,
            "x": report.x_coord,
            "y": report.y_coord,
            # the archive maps out-of-range floors (plugin floor ids) to 0
            "z": report.z_coord if report.z_coord <= 3 else 0,
            "world_number": report.world_number,
            "on_members_world": report.on_members_world,
            "on_pvp_world": report.on_pvp_world,
            "manual_detect": report.manual_detect,
            "equip_ge_value": report.equip_ge_value,
            **report.equipment.model_dump(),
        }
    )


async def insert_report_events(
    client: aiohttp.ClientSession,
    url: str,
    rows: list[bytes],
) -> Exception | None:
    """Insert JSONEachRow rows and return an error instead of raising.

    wait_end_of_query keeps the response open until ClickHouse has stored the
    part, so callers can commit Kafka offsets only after the insert is durable.
    """
    try:
        async with client.post(
            url,
            params={
                "query": INSERT_REPORTS_QUERY,
                "wait_end_of_query": "1",
                "async_insert": "0",
            },
            data=b"\n".join(rows),
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                # the body carries the actual cause (type mismatch,
                # TOO_MANY_PARTS, auth); keep it readable in the restart loop
                body = await response.text()
                return RuntimeError(
                    f"ClickHouse insert failed with HTTP {response.status}: "
                    f"{body[:200]}"
                )
            await response.read()
    except aiohttp.ClientError as err:
        return err
    return None
