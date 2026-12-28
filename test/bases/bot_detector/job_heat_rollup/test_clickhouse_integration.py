"""Live ClickHouse regression for the heat cascade.

The fakes model service decisions, not SQL semantics: sparse-tile
preservation, late-arrival propagation, repair verification, and map cutoff
behavior are exactly the behaviors a fake gets wrong, so they are pinned
against the real engine here. Run against a DISPOSABLE ClickHouse (the dev
compose publishes one at 127.0.0.1:18123):

    HEAT_IT_CLICKHOUSE_URL=http://127.0.0.1:18123/ \\
    HEAT_IT_CLICKHOUSE_PASSWORD=clickhouse \\
    uv run pytest test/bases/bot_detector/job_heat_rollup/test_clickhouse_integration.py

Skipped unless HEAT_IT_CLICKHOUSE_URL is set. The repositories' SQL is
baked to the analytics tables, so the test drops and recreates the
analytics database from the initdb DDL -- never aim it at a server whose
data you care about. The repair and map tests execute the shipped SQL:
extracted from the README and asserted against the page.
"""

import asyncio
import os
import re
from pathlib import Path

import orjson
import pytest
from bot_detector.clickhouse import ClickHouseClient
from bot_detector.job_heat_rollup.promote import promote_cascade

URL = os.environ.get("HEAT_IT_CLICKHOUSE_URL", "")
PASSWORD = os.environ.get("HEAT_IT_CLICKHOUSE_PASSWORD", "clickhouse")
MARGIN_SECONDS = 60

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not URL, reason="HEAT_IT_CLICKHOUSE_URL not set"),
]

ROOT = Path(__file__).resolve().parents[4]
INITDB = ROOT / "_infra" / "_clickhouse" / "initdb"


def _statements(text: str) -> list[str]:
    """Split an initdb file into executable statements, dropping comments."""
    lines = [line.split("--", 1)[0].rstrip() for line in text.splitlines()]
    return [chunk.strip() for chunk in "\n".join(lines).split(";") if chunk.strip()]


def _readme_sql(marker: str) -> str:
    """Extract one runbook SQL block from the shipped README."""
    readme = (INITDB.parent / "README.md").read_text()
    match = re.search(r"```sql\n(" + re.escape(marker) + r".*?)```", readme, re.S)
    assert match, f"runbook block not found: {marker}"
    return match.group(1)


def _closed_hour(now: int, margin_seconds: int) -> tuple[int, int, list[int]]:
    """(start, end, quarters) of the newest fully closed, margin-aged hour."""
    closed = now - margin_seconds - (now - margin_seconds) % 900
    hour_end = closed - closed % 3600
    return hour_end - 3600, hour_end, [hour_end - 3600 + k * 900 for k in range(4)]


async def _setup(client: ClickHouseClient) -> None:
    error = await client.execute("DROP DATABASE IF EXISTS analytics")
    assert error is None
    for name in ("01_analytics.sql", "02_heat_cascade.sql"):
        text = (INITDB / name).read_text()
        for sql in _statements(text):
            error = await client.execute(sql)
            assert error is None, f"{name}: {sql[:80]}"


async def _seed(client: ClickHouseClient, rows: list[dict]) -> None:
    payload = b"\n".join(orjson.dumps(row) for row in rows)
    error = await client.insert_json_each_row(
        "analytics.report_events"
        " (reported_at, reporting_id, reported_id, region_id, x, y, z,"
        " world_number, on_members_world, on_pvp_world, manual_detect)",
        [payload],
    )
    assert error is None


async def _hour_tiles(client: ClickHouseClient, hour_start: int) -> list[list[str]]:
    rows = await client.rows(
        "SELECT x, y, sum(reports) FROM analytics.heat_1h FINAL "
        f"WHERE slot = fromUnixTimestamp({hour_start}) "
        "GROUP BY x, y ORDER BY x, y FORMAT TSV"
    )
    assert not isinstance(rows, Exception)
    return rows


async def _promote(client: ClickHouseClient) -> list:
    results = await promote_cascade(client, margin_seconds=MARGIN_SECONDS)
    assert all(r.error is None for r in results)
    return results


def _tile_a() -> dict:
    return dict(
        z=0,
        x=100,
        y=100,
        region_id=0,
        world_number=301,
        on_members_world=0,
        on_pvp_world=0,
        manual_detect=0,
    )


@pytest.mark.asyncio
async def test_sparse_tiles_and_late_arrival_on_real_clickhouse() -> None:
    # mirrors the manual repro that found the per-tile completeness bug:
    # tile A is reported in every quarter of an hour, tile B only in the
    # first quarter. Both tiles must publish with exact counts. Two late
    # cases follow: a new tile in an already promoted quarter, and the
    # FIRST report for the missing quarter of the previous hour -- that
    # slot has no stored version, and the raw layer must promote it anyway,
    # or the previous hour would stay missing.
    client = ClickHouseClient(url=URL, user="default", password=PASSWORD)
    async with client:
        now_value = await client.scalar("SELECT toUnixTimestamp(now()) FORMAT TSV")
        assert isinstance(now_value, str)
        now = int(now_value)
        hour_start, _hour_end, quarters = _closed_hour(now, MARGIN_SECONDS)
        prev_start = hour_start - 3600
        prev_quarters = [prev_start + k * 900 for k in range(3)]
        tile_a = _tile_a()
        tile_b = dict(tile_a, x=200, y=200)
        rows = [
            dict(tile_a, reported_at=q + 60, reporting_id=1, reported_id=101 + k)
            for k, q in enumerate(quarters)
        ]
        rows.append(
            dict(tile_b, reported_at=quarters[0] + 60, reporting_id=2, reported_id=105)
        )
        rows += [
            dict(tile_a, reported_at=q + 60, reporting_id=4, reported_id=201 + k)
            for k, q in enumerate(prev_quarters)
        ]

        await _setup(client)
        await _seed(client, rows)
        await _promote(client)
        # both tiles survive the hour rollup: 4 reports on tile A AND
        # the single report on sparse tile B
        assert await _hour_tiles(client, hour_start) == [
            ["100", "100", "4"],
            ["200", "200", "1"],
        ]
        players = await client.scalar(
            "SELECT uniqExactMerge(players) FROM analytics.heat_1h FINAL "
            f"WHERE slot = fromUnixTimestamp({hour_start}) AND x = 100"
        )
        assert players == "4"
        # three quarters make no complete hour: no rollup yet
        assert await _hour_tiles(client, prev_start) == []

        late = dict(tile_b, x=300, y=300)
        await _seed(
            client,
            [
                dict(
                    late, reported_at=quarters[1] + 60, reporting_id=3, reported_id=106
                ),
                dict(
                    tile_a,
                    reported_at=prev_quarters[2] + 900 + 60,
                    reporting_id=5,
                    reported_id=204,
                ),
            ],
        )
        await _promote(client)
        assert await _hour_tiles(client, hour_start) == [
            ["100", "100", "4"],
            ["200", "200", "1"],
            ["300", "300", "1"],
        ]
        assert await _hour_tiles(client, prev_start) == [["100", "100", "4"]]
        quarters_rows = await client.rows(
            "SELECT x, y, reports FROM analytics.heat_15m FINAL "
            f"WHERE slot = fromUnixTimestamp({quarters[1]}) "
            "ORDER BY x FORMAT TSV"
        )
        assert not isinstance(quarters_rows, Exception)
        assert quarters_rows == [["100", "100", "1"], ["300", "300", "1"]]

        # an idle re-run changes nothing (clock may have opened a new
        # empty slot, so statements are allowed; rows are not)
        await _promote(client)
        assert await _hour_tiles(client, hour_start) == [
            ["100", "100", "4"],
            ["200", "200", "1"],
            ["300", "300", "1"],
        ]
        assert await _hour_tiles(client, prev_start) == [["100", "100", "4"]]


@pytest.mark.asyncio
async def test_runbook_repair_restores_stale_and_missing_slots() -> None:
    # the runbook scenario with UNALIGNED bounds: one stale slot (a second
    # report on a promoted quarter) and one missing slot (the first report
    # for a never promoted quarter), both beyond the 4h rerun lookback. The
    # job cannot see them. The manual repair -- executed from the shipped
    # README SQL -- does, and the chain self-heals through _src_ver. The
    # downstream check must flag the hour before the repair, reject a
    # diverged total, and pass after the job reconciles it.
    client = ClickHouseClient(url=URL, user="default", password=PASSWORD)
    async with client:
        now_value = await client.scalar("SELECT toUnixTimestamp(now()) FORMAT TSV")
        now = int(now_value)
        hour_start, _hour_end, quarters = _closed_hour(now, MARGIN_SECONDS)
        old_start = hour_start - 6 * 3600
        old_quarters = [old_start + k * 900 for k in range(4)]
        tile_a = _tile_a()
        # recent quarters advance the watermark so the old hour sits far
        # outside the rerun lookback
        await _setup(client)
        await _seed(
            client,
            [
                dict(tile_a, reported_at=q + 60, reporting_id=1, reported_id=401 + k)
                for k, q in enumerate(quarters)
            ]
            + [
                dict(tile_a, reported_at=q + 60, reporting_id=1, reported_id=301 + k)
                for k, q in enumerate(old_quarters[:3])
            ],
        )
        await _promote(client)
        assert await _hour_tiles(client, old_start) == []  # hour incomplete

        # the stale report (a second one on a promoted quarter) and the
        # missing quarter's first report
        await _seed(
            client,
            [
                dict(
                    tile_a,
                    reported_at=old_quarters[0] + 120,
                    reporting_id=2,
                    reported_id=305,
                ),
                dict(
                    tile_a,
                    reported_at=old_quarters[3] + 60,
                    reporting_id=3,
                    reported_id=304,
                ),
            ],
        )
        await _promote(client)
        # the job cannot help: both slots sit outside its lookback
        assert await _hour_tiles(client, old_start) == []

        # unaligned repair bounds: the shipped SQL must align them itself
        f = old_start + 450
        t = old_start + 3300
        find = (
            _readme_sql("SELECT raw.slot")
            .replace("{from}", str(f))
            .replace("{to}", str(t))
        )

        # the downstream check flags the hour as missing before the repair
        downstream_sql = (
            _readme_sql("SELECT raw.bucket")
            .replace("{from}", str(f))
            .replace("{to}", str(t))
        )
        flagged = await client.rows(downstream_sql)
        assert not isinstance(flagged, Exception)
        assert flagged == [[str(old_start)]]

        # runbook step 1: find slots whose raw and promoted counts differ
        wrong = await client.rows(find)
        assert not isinstance(wrong, Exception)
        assert wrong == [[str(old_quarters[0])], [str(old_quarters[3])]]

        # runbook step 2: whole-slot insert for exactly those slots
        insert = (
            _readme_sql("INSERT INTO analytics.heat_15m")
            .replace("{from}", str(f))
            .replace("{to}", str(t))
            .replace("{slot_a}", str(old_quarters[0]))
            .replace("{slot_b}", str(old_quarters[3]))
        )
        error = await client.execute(insert)
        assert error is None

        # runbook step 3: run the job once
        await _promote(client)

        # runbook step 4: both verification queries return no rows
        assert await client.rows(find) == []
        downstream = await client.rows(downstream_sql)
        assert downstream == []

        # the hour publishes with exact counts: 2 + 1 + 1 + 1 reports
        assert await _hour_tiles(client, old_start) == [["100", "100", "5"]]

        # a diverged child total must not pass verification: force reports
        # to 99 while the consumed version stays current
        error = await client.execute(
            f"ALTER TABLE analytics.heat_1h UPDATE reports = 99 "
            f"WHERE slot = fromUnixTimestamp({old_start}) "
            "SETTINGS mutations_sync = 1"
        )
        assert error is None
        assert await client.rows(find) == []  # raw layer looks clean
        flagged = await client.rows(downstream_sql)
        assert flagged == [[str(old_start)]]  # the totals check catches it

        # the job reconciles the count back to the parents
        await _promote(client)
        assert await _hour_tiles(client, old_start) == [["100", "100", "5"]]
        assert await client.rows(downstream_sql) == []


@pytest.mark.asyncio
async def test_map_cutoff_selects_closed_slots() -> None:
    # the map's cutoff rule: [cutoff - window, cutoff), where the cutoff is
    # the newest grain-aligned slot end at least the promotion margin old.
    # With a 15m grain and a 15m window this covers exactly the newest
    # eligible slot -- the case the old bounds always returned empty for.
    client = ClickHouseClient(url=URL, user="default", password=PASSWORD)
    async with client:
        now_value = await client.scalar("SELECT toUnixTimestamp(now()) FORMAT TSV")
        now = int(now_value)
        _hour_start, _hour_end, _quarters = _closed_hour(now, MARGIN_SECONDS)
        # seed the newest 20 eligible quarters (5h): every aligned cutoff
        # window [cutoff - 900, cutoff) then covers exactly one seeded slot
        newest = (now - MARGIN_SECONDS - 900) // 900 * 900
        quarters = [newest - k * 900 for k in range(20)][::-1]
        tile_a = _tile_a()
        tile_b = dict(tile_a, x=200, y=200)
        await _setup(client)
        # alternate tiles and counts between quarters, so the expected
        # result depends on WHICH quarter the window selects: a cutoff
        # shifted by one quarter returns a different tile and count
        rows = []
        for i, q in enumerate(quarters):
            if i % 2 == 0:
                rows += [
                    dict(
                        tile_a, reported_at=q + 30, reporting_id=1, reported_id=501 + i
                    ),
                    dict(
                        tile_a, reported_at=q + 31, reporting_id=1, reported_id=601 + i
                    ),
                ]
            else:
                rows.append(
                    dict(
                        tile_b, reported_at=q + 60, reporting_id=2, reported_id=701 + i
                    )
                )
        await _seed(client, rows)
        await _promote(client)

        async def run_pinned(sql: str) -> list[list[str]]:
            # the query clock is pinned by re-reading until it stays inside
            # one quarter alignment; the single expected result then depends
            # on exactly which quarter the window selects
            for _ in range(5):
                before = await client.scalar("SELECT toUnixTimestamp(now()) FORMAT TSV")
                rows = await client.rows(sql)
                after = await client.scalar("SELECT toUnixTimestamp(now()) FORMAT TSV")
                b, a = int(before), int(after)
                if (b - 1800) // 900 == (a - 1800) // 900:
                    return rows, (b - 1800) // 900 * 900
            raise AssertionError("clock straddled a quarter boundary repeatedly")

        heat_sql = """
SELECT intDiv(x, 64), intDiv(y, 64), sum(reports), uniqExactMerge(players)
FROM analytics.heat_15m FINAL
WHERE slot >= toStartOfInterval(now() - toIntervalSecond(1800), INTERVAL 900 SECOND) - toIntervalSecond(900)
  AND slot < toStartOfInterval(now() - toIntervalSecond(1800), INTERVAL 900 SECOND)
  AND z = 0
GROUP BY intDiv(x, 64), intDiv(y, 64) FORMAT TSV"""
        heat, cutoff = await run_pinned(heat_sql)
        slot = cutoff - 900
        i = quarters.index(slot)
        assert heat == (
            [["1", "1", "2", "2"]] if i % 2 == 0 else [["3", "3", "1", "1"]]
        )

        hotspots_sql = """
SELECT rx * 256 + ry, rx * 64 + 32, ry * 64 + 32,
       uniqExactMerge(players) AS u, sum(reports) AS n
FROM analytics.heat_15m FINAL
WHERE slot >= toStartOfInterval(now() - toIntervalSecond(1800), INTERVAL 900 SECOND) - toIntervalSecond(900)
  AND slot < toStartOfInterval(now() - toIntervalSecond(1800), INTERVAL 900 SECOND)
  AND z = 0
GROUP BY rx, ry ORDER BY u DESC LIMIT 8 FORMAT TSV"""
        hotspots, cutoff = await run_pinned(hotspots_sql)
        slot = cutoff - 900
        i = quarters.index(slot)
        assert hotspots == (
            [["257", "96", "96", "2", "2"]]
            if i % 2 == 0
            else [["771", "224", "224", "1", "1"]]
        )

        # the tested predicates stay in sync with the shipped page (both
        # rollup queries carry the identical WHERE block)
        page = (ROOT / "_infra" / "_clickhouse" / "map" / "index.html").read_text()
        assert (
            page.count(
                "WHERE ${src.slot} >= toStartOfInterval(now() - toIntervalSecond(${PROMOTION_MARGIN_SEC}), "
                "INTERVAL ${src.grainSec} SECOND) - toIntervalSecond(${state.windowSec})"
            )
            == 2
        )
        assert (
            page.count(
                "AND ${src.slot} < toStartOfInterval(now() - toIntervalSecond(${PROMOTION_MARGIN_SEC}), "
                "INTERVAL ${src.grainSec} SECOND)"
            )
            == 2
        )


@pytest.mark.asyncio
async def test_unchanged_tick_skips_chained_layers_with_unmerged_versions() -> None:
    # a re-promoted slot exists in two versions until background merges
    # collapse it. The count reads must deduplicate (FINAL): otherwise every
    # tick sees a false count mismatch and rewrites the chain forever.
    client = ClickHouseClient(url=URL, user="default", password=PASSWORD)
    async with client:
        now_value = await client.scalar("SELECT toUnixTimestamp(now()) FORMAT TSV")
        now = int(now_value)
        hour_start, _hour_end, quarters = _closed_hour(now, MARGIN_SECONDS)
        tile_a = _tile_a()
        await _setup(client)
        await _seed(
            client,
            [
                dict(tile_a, reported_at=q + 60, reporting_id=1, reported_id=801 + k)
                for k, q in enumerate(quarters)
            ],
        )
        error = await client.execute("SYSTEM STOP MERGES analytics.heat_15m")
        assert error is None
        error = await client.execute("SYSTEM STOP MERGES analytics.heat_1h")
        assert error is None
        try:
            await _promote(client)
            assert await _hour_tiles(client, hour_start) == [["100", "100", "4"]]

            # two late reports: two quarters are re-promoted. The old and
            # new versions now coexist in both tables (merges are stopped).
            # The pause keeps the ingest second strictly behind the next
            # write second: the same-second hedge may otherwise re-refresh
            # the slot once more and turn this unchanged tick into a rewrite.
            await _seed(
                client,
                [
                    dict(
                        tile_a,
                        reported_at=quarters[0] + 90,
                        reporting_id=7,
                        reported_id=701,
                    ),
                    dict(
                        tile_a,
                        reported_at=quarters[1] + 90,
                        reporting_id=7,
                        reported_id=702,
                    ),
                ],
            )
            await asyncio.sleep(1.1)
            await _promote(client)
            assert await _hour_tiles(client, hour_start) == [["100", "100", "6"]]

            # the next tick is unchanged: no chained insert despite the
            # unmerged second versions still sitting in the tables
            results = await promote_cascade(client, margin_seconds=MARGIN_SECONDS)
            assert all(r.error is None for r in results)
            assert results[1].slots is None
            assert results[2].slots is None
            assert results[3].slots is None
            assert await _hour_tiles(client, hour_start) == [["100", "100", "6"]]
        finally:
            await client.execute("SYSTEM START MERGES analytics.heat_15m")
            await client.execute("SYSTEM START MERGES analytics.heat_1h")
