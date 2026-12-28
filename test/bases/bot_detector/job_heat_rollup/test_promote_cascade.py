import re

import pytest
from bot_detector.job_heat_rollup.layers import LAYERS
from bot_detector.job_heat_rollup.promote import complete_child_slots, promote_cascade

# 2026-01-01 14:00 UTC shape: day 100, top of the hour
NOW_HOUR = 100 * 86400 + 14 * 3600
DAY = 86400
HOUR = 3600

# seeded rows carry a realistic wall-clock _ver: two days ago, in ms. The
# default promotion margin is 1800s, so at NOW_HOUR the newest eligible slot
# starts at NOW_HOUR - 2700.
OLD_VER_MS = (NOW_HOUR - 2 * DAY) * 1000
# report_events stamps for seeded slots: ingested one slot before the seeded
# _ver's write second, so seeding alone never opens the late-arrival gate.
OLD_INGEST_S = NOW_HOUR - 2 * DAY - 900

GRAINS = {layer.table: layer.grain_seconds for layer in LAYERS}
LAYER_BY_TABLE = {layer.table: layer for layer in LAYERS}


def _contiguous(lo: int, hi: int, step: int, ver: int = OLD_VER_MS) -> dict[int, int]:
    """Raw-table seed: slot starts lo..hi inclusive, one version."""
    return {slot: ver for slot in range(lo, hi + step, step)}


def _child_contiguous(
    lo: int, hi: int, step: int, ver: int = OLD_VER_MS, src: int = OLD_VER_MS
) -> dict[int, tuple[int, int]]:
    """Chained-table seed: (ver, src_ver) per bucket. The default src claims
    the bucket consumed parent revisions up to OLD_VER_MS."""
    return {slot: (ver, src) for slot in range(lo, hi + step, step)}


class FakeRunner:
    """Models persisted slot state and executed SQL.

    tables maps each heat table to slot -> (_ver ms, _src_ver ms | None);
    ingest maps report_events slots to their newest ingested_at (epoch
    seconds). execute() mutates this state the way the real INSERT SELECT
    would: a raw insert writes only slots that have reports, a chained
    insert publishes only buckets whose parent slots are all present and
    records the consumed parent revision. Assertions therefore check
    persisted results, not SQL strings.
    """

    def __init__(
        self,
        now: int,
        tables: dict[str, object],
        ingest: dict[int, int] | None = None,
    ):
        self.now = now
        self.tables: dict[str, dict[int, tuple[int, int | None]]] = {}
        for table, state in tables.items():
            if state is None:
                self.tables[table] = {}
            elif isinstance(state, dict):
                self.tables[table] = {
                    slot: value if isinstance(value, tuple) else (value, None)
                    for slot, value in state.items()
                }
            else:
                lo, hi = state
                self.tables[table] = {
                    slot: (OLD_VER_MS, None)
                    for slot in range(lo, hi + GRAINS[table], GRAINS[table])
                }
        if ingest is None:
            self.ingest = {
                slot: OLD_INGEST_S for slot in self.tables.get("analytics.heat_15m", {})
            }
        else:
            self.ingest = dict(ingest)
        # report counts per table and slot/bucket: seeded slots and buckets
        # hold consistent counts (one report per quarter, summed per bucket)
        self.reports: dict[str, dict[int, int]] = {}
        for layer in LAYERS:
            table = layer.table
            state = self.tables.get(table, {})
            reps: dict[int, int] = {}
            if layer.is_raw:
                for slot in state:
                    reps[slot] = 1
            else:
                parent = self.tables.get(layer.source_table or "", {})
                parent_reports = self.reports.get(layer.source_table or "", {})
                for bucket, (_, src) in state.items():
                    if src is None:
                        continue
                    reps[bucket] = sum(
                        parent_reports.get(slot, 0)
                        for slot in range(
                            bucket,
                            bucket + layer.grain_seconds,
                            layer.parent_grain_seconds or 0,
                        )
                        if slot in parent
                    )
            self.reports[table] = reps
        self.executed: list[str] = []
        self._ver = OLD_VER_MS

    async def execute(self, sql: str) -> Exception | None:
        self.executed.append(sql)
        if not sql.startswith("INSERT INTO"):
            return None
        table = sql.split("INSERT INTO ", 1)[1].split("\n", 1)[0].strip()
        self._ver += 1
        epochs = [int(x) for x in re.findall(r"fromUnixTimestamp\((\d+)\)", sql)]
        layer = LAYER_BY_TABLE[table]
        if layer.is_raw:
            for slot in epochs:
                if slot in self.ingest:  # no reports -> no rows written
                    self.tables[table][slot] = (self._ver, None)
                    self.reports[table].setdefault(slot, 1)
            return None
        parent = self.tables.get(layer.source_table or "", {})
        buckets = {slot // layer.grain_seconds * layer.grain_seconds for slot in epochs}
        for bucket in sorted(buckets):
            required = range(
                bucket, bucket + layer.grain_seconds, layer.parent_grain_seconds or 0
            )
            if not all(slot in parent for slot in required):
                continue  # the insert's completeness check refuses the bucket
            src_ver = max(parent[slot][0] for slot in required)
            self.tables[table][bucket] = (self._ver, src_ver)
            self.reports[table][bucket] = sum(
                self.reports.get(layer.source_table or "", {}).get(slot, 0)
                for slot in required
            )
        return None

    async def scalar(self, sql: str) -> str | None | Exception:
        if "toUnixTimestamp(now())" in sql:
            return str(self.now)
        if "toUnixTimestamp(max(slot))" in sql:
            slots = self.tables.get(_table_of(sql), {})
            return str(max(slots)) if slots else None
        raise AssertionError(f"unexpected scalar: {sql}")

    async def rows(self, sql: str) -> list[list[str]] | Exception:
        if "max(toUnixTimestamp(ingested_at))" in sql:
            lo, hi = (int(x) for x in re.findall(r"fromUnixTimestamp\((\d+)\)", sql))
            return [
                [str(slot), str(self.ingest[slot])]
                for slot in sorted(self.ingest)
                if lo <= slot < hi
            ]
        if "max(_src_ver)" in sql:
            table = _table_of(sql)
            state = self.tables.get(table, {})
            return [
                [str(slot), str(state[slot][1]), str(self.reports[table][slot])]
                for slot in sorted(state)
                if state[slot][1] is not None
            ]
        if "max(_ver)" in sql:
            table = _table_of(sql)
            state = self.tables.get(table, {})
            bounds = re.findall(r"fromUnixTimestamp\((\d+)\)", sql)
            if "WHERE slot >=" in sql:
                lo, hi = (int(x) for x in bounds)
                span = (slot for slot in sorted(state) if lo <= slot < hi)
            else:
                span = sorted(state)
            return [
                [str(slot), str(state[slot][0]), str(self.reports[table][slot])]
                for slot in span
            ]
        raise AssertionError(f"unexpected rows query: {sql}")


def _table_of(sql: str) -> str:
    tail = sql[sql.index("FROM ") + len("FROM ") :]
    return tail.split(" ", 1)[0].removesuffix(" FINAL").strip()


def _inserts(runner: FakeRunner, table: str) -> list[str]:
    return [sql for sql in runner.executed if f"INSERT INTO {table}" in sql]


def _slot_list(sql: str) -> set[int]:
    """The slot filter values of an insert (raw slots or parent slots)."""
    return {int(x) for x in re.findall(r"fromUnixTimestamp\((\d+)\)", sql)}


def _all_empty() -> dict[str, None]:
    return {layer.table: None for layer in LAYERS}


def _first_run_ingest() -> dict[int, int]:
    """Reports for every quarter of the newest 24h backfill window."""
    window = range(NOW_HOUR - 88200, NOW_HOUR - 1800, 900)
    return {slot: OLD_INGEST_S for slot in window}


@pytest.mark.asyncio
async def test_cascade_first_run_backfills_three_layers() -> None:
    # fresh install, mid-day: the 15m layer backfills the newest 24h, 1h and
    # 6h promote their complete buckets, and the day layer finds no complete
    # prior-day slot yet (the backfill is capped to the newest 24h)
    runner = FakeRunner(NOW_HOUR, _all_empty(), ingest=_first_run_ingest())
    results = await promote_cascade(runner)
    assert [r.layer.name for r in results] == ["15m", "1h", "6h", "24h"]
    assert all(r.error is None for r in results)
    assert set(runner.tables["analytics.heat_15m"]) == set(_first_run_ingest())
    assert set(runner.tables["analytics.heat_1h"]) == set(
        range(NOW_HOUR - DAY, NOW_HOUR - 3600, HOUR)
    )
    assert set(runner.tables["analytics.heat_6h"]) == {
        NOW_HOUR - 72000,
        NOW_HOUR - 50400,
        NOW_HOUR - 28800,
    }
    assert not runner.tables["analytics.heat_24h"]
    # every promoted hour recorded the raw layer's write version as the
    # parent revision it consumed
    consumed = {src for _, src in runner.tables["analytics.heat_1h"].values()}
    assert consumed == {OLD_VER_MS + 1}


@pytest.mark.asyncio
async def test_identical_tick_issues_no_statements() -> None:
    # same clock, no new or late reports, no parent revisions: every layer
    # skips and the second tick issues zero statements
    runner = FakeRunner(NOW_HOUR, _all_empty(), ingest=_first_run_ingest())
    await promote_cascade(runner)
    statements_after_first_tick = len(runner.executed)
    assert statements_after_first_tick > 0
    await promote_cascade(runner)
    assert len(runner.executed) == statements_after_first_tick


@pytest.mark.asyncio
async def test_noop_when_everything_is_promoted() -> None:
    # fully promoted grids with stale ingest stamps: zero statements on the
    # first tick
    tables = {
        "analytics.heat_15m": _contiguous(NOW_HOUR - 3 * DAY, NOW_HOUR - 900, 900),
        "analytics.heat_1h": _child_contiguous(
            NOW_HOUR - 3 * DAY, NOW_HOUR - 3600, HOUR
        ),
        "analytics.heat_6h": _child_contiguous(
            NOW_HOUR - 3 * DAY - 7200, NOW_HOUR - 21600, 21600
        ),
        "analytics.heat_24h": _child_contiguous(
            NOW_HOUR - 223200, NOW_HOUR - 136800, DAY
        ),
    }
    runner = FakeRunner(NOW_HOUR, tables)
    await promote_cascade(runner)
    assert runner.executed == []


@pytest.mark.asyncio
async def test_new_slot_promotes_without_new_reports() -> None:
    # two reports exist before the first tick; the second report's slot only
    # becomes eligible on the next tick. Eligibility is a pure function of
    # the clock, so the slot is promoted even though no new rows arrived --
    # it must never be stranded behind an ingestion-activity gate.
    runner = FakeRunner(
        NOW_HOUR,
        _all_empty(),
        ingest={NOW_HOUR - 2700: OLD_INGEST_S, NOW_HOUR - 1800: OLD_INGEST_S},
    )
    await promote_cascade(runner)
    assert set(runner.tables["analytics.heat_15m"]) == {NOW_HOUR - 2700}
    runner.now += 900
    await promote_cascade(runner)
    assert set(runner.tables["analytics.heat_15m"]) == {
        NOW_HOUR - 2700,
        NOW_HOUR - 1800,
    }
    assert len(_inserts(runner, "analytics.heat_15m")) == 2


@pytest.mark.asyncio
async def test_late_arrival_refreshes_its_slot_and_propagates() -> None:
    # a report ingested after its slot was promoted: the raw layer re-promotes
    # exactly that slot, the hour is stale against its per-bucket _src_ver,
    # and the refresh propagates to 6h in the same tick. Buckets that are not
    # complete at their own grain pick the refresh up when they become
    # computable -- the day bucket here is still open, so it stays untouched.
    tables = {
        "analytics.heat_15m": _contiguous(NOW_HOUR - 3 * DAY, NOW_HOUR - 900, 900),
        "analytics.heat_1h": _child_contiguous(
            NOW_HOUR - 3 * DAY, NOW_HOUR - 3600, HOUR
        ),
        "analytics.heat_6h": _child_contiguous(
            NOW_HOUR - 3 * DAY - 7200, NOW_HOUR - 21600, 21600
        ),
        "analytics.heat_24h": _child_contiguous(
            NOW_HOUR - 223200, NOW_HOUR - 136800, DAY
        ),
    }
    runner = FakeRunner(NOW_HOUR, tables)
    late = NOW_HOUR - 10800
    runner.ingest[late] = NOW_HOUR - 2 * DAY + 60  # ingested after promotion
    results = await promote_cascade(runner)
    assert all(r.error is None for r in results)
    assert runner.tables["analytics.heat_15m"][late] == (OLD_VER_MS + 1, None)
    assert runner.tables["analytics.heat_1h"][late] == (OLD_VER_MS + 2, OLD_VER_MS + 1)
    assert runner.tables["analytics.heat_6h"][NOW_HOUR - 28800] == (
        OLD_VER_MS + 3,
        OLD_VER_MS + 2,
    )
    # no churn: untouched buckets keep their seeded versions
    assert runner.tables["analytics.heat_1h"][NOW_HOUR - 7200] == (
        OLD_VER_MS,
        OLD_VER_MS,
    )
    assert not _inserts(runner, "analytics.heat_24h")
    assert [r.layer.name for r in results if r.slots is not None] == [
        "15m",
        "1h",
        "6h",
    ]


@pytest.mark.asyncio
async def test_bucket_refresh_tracks_its_own_parents() -> None:
    # revisions on two hours of one bucket-chain, hour A's landing between
    # the child's last read and its last write. A table-wide cutoff (the old
    # design) takes hour B's insert version, hides hour A's revision forever,
    # and leaves the hour stale; the per-bucket _src_ver refreshes both.
    tables = {
        "analytics.heat_15m": _contiguous(
            NOW_HOUR - 3 * DAY, NOW_HOUR - 900, 900, ver=OLD_VER_MS - 2000
        ),
        "analytics.heat_1h": _child_contiguous(
            NOW_HOUR - 3 * DAY, NOW_HOUR - 3600, HOUR, src=OLD_VER_MS - 1000
        ),
        "analytics.heat_6h": _child_contiguous(
            NOW_HOUR - 3 * DAY - 7200,
            NOW_HOUR - 21600,
            21600,
            ver=OLD_VER_MS + 1000,
            src=OLD_VER_MS,
        ),
        "analytics.heat_24h": _child_contiguous(
            NOW_HOUR - 223200,
            NOW_HOUR - 136800,
            DAY,
            ver=OLD_VER_MS + 2000,
            src=OLD_VER_MS + 1000,
        ),
    }
    runner = FakeRunner(NOW_HOUR, tables)
    hour_a = NOW_HOUR - 10800
    hour_b = NOW_HOUR - 14400
    # both revisions land inside the race window (after the child's last
    # read at OLD_VER_MS - 1000, before its write at OLD_VER_MS)
    runner.tables["analytics.heat_15m"][hour_a] = (OLD_VER_MS - 500, None)
    runner.tables["analytics.heat_15m"][hour_b] = (OLD_VER_MS + 500, None)
    results = await promote_cascade(runner)
    assert all(r.error is None for r in results)
    assert not _inserts(runner, "analytics.heat_15m")
    assert runner.tables["analytics.heat_1h"][hour_a] == (
        OLD_VER_MS + 1,
        OLD_VER_MS - 500,
    )
    assert runner.tables["analytics.heat_1h"][hour_b] == (
        OLD_VER_MS + 1,
        OLD_VER_MS + 500,
    )
    # the containing 6h bucket sees the hour revisions and refreshes too
    assert runner.tables["analytics.heat_6h"][NOW_HOUR - 28800] == (
        OLD_VER_MS + 2,
        OLD_VER_MS + 1,
    )
    assert not _inserts(runner, "analytics.heat_24h")


@pytest.mark.asyncio
async def test_gap_in_parent_coverage_is_carried_not_hidden() -> None:
    # outage gap: 15m slots exist for the newest ~24h except day-100 hours
    # 05:00-08:59. The 1h layer promotes exactly the fully covered hours (in
    # epoch terms), the 6h layer only its one complete bucket (the 05:00 gap
    # hour falls inside the 00:00-06:00 bucket), and the day layer nothing --
    # the gap is carried up instead of hiding an undercount.
    gap_hours = (5, 6, 7, 8)
    slots = {
        slot
        for slot in range(NOW_HOUR - DAY, NOW_HOUR - 900, 900)
        if (slot % DAY) // HOUR not in gap_hours
    }
    tables = {
        "analytics.heat_15m": {slot: OLD_VER_MS for slot in slots},
        "analytics.heat_1h": None,
        "analytics.heat_6h": None,
        "analytics.heat_24h": None,
    }
    runner = FakeRunner(NOW_HOUR, tables)
    results = await promote_cascade(runner)
    assert all(r.error is None for r in results)
    gap_starts = {
        NOW_HOUR - 32400,
        NOW_HOUR - 28800,
        NOW_HOUR - 25200,
        NOW_HOUR - 21600,
    }
    expected_hours = set(range(NOW_HOUR - DAY, NOW_HOUR - 3600, HOUR)) - gap_starts
    assert set(runner.tables["analytics.heat_1h"]) == expected_hours
    assert set(runner.tables["analytics.heat_6h"]) == {NOW_HOUR - 72000}
    assert not runner.tables["analytics.heat_24h"]
    assert not _inserts(runner, "analytics.heat_15m")


@pytest.mark.asyncio
async def test_catch_up_is_capped_and_ordered() -> None:
    # deep backlog with a misaligned parent edge: the raw layer catches up
    # oldest-first capped at one backfill span per tick, and the 1h layer
    # takes the newest capped set of complete hours
    misaligned_min = NOW_HOUR - 25 * DAY + 900
    seeded = _contiguous(misaligned_min, NOW_HOUR - 24 * DAY, 900)
    catch_up_window = range(
        NOW_HOUR - 24 * DAY + 900, NOW_HOUR - 24 * DAY + 900 + 96 * 900, 900
    )
    tables = {
        "analytics.heat_15m": seeded,
        "analytics.heat_1h": None,
        "analytics.heat_6h": None,
        "analytics.heat_24h": None,
    }
    ingest = {slot: OLD_INGEST_S for slot in list(seeded) + list(catch_up_window)}
    runner = FakeRunner(NOW_HOUR, tables, ingest=ingest)
    results = await promote_cascade(runner)
    assert all(r.error is None for r in results)
    inserted_raw = _slot_list(_inserts(runner, "analytics.heat_15m")[-1])
    assert inserted_raw == set(catch_up_window)
    # newest capped set of complete hours: the last complete hour ends one
    # quarter before the raw coverage edge
    newest_complete = NOW_HOUR - 24 * DAY + 82800
    expected_hours = {newest_complete - k * HOUR for k in range(24)}
    assert set(runner.tables["analytics.heat_1h"]) == expected_hours


@pytest.mark.asyncio
async def test_first_report_for_missing_quarter_completes_the_hour() -> None:
    # three quarters of an hour were promoted; the fourth quarter gets its
    # first report inside the rerun lookback. The quarter sits BELOW the
    # watermark (a later slot moved it past), so normal catch-up can never
    # select it: only the no-stored-version rule promotes it. Without that
    # rule the hour never reaches four quarters and the rollup stays
    # missing.
    hour = NOW_HOUR - 7200
    three_quarters = [hour, hour + 900, hour + 1800]
    missing = hour + 2700
    later = hour + 3600
    seeded = three_quarters + [later]
    tables = {
        "analytics.heat_15m": {slot: OLD_VER_MS for slot in seeded},
        "analytics.heat_1h": None,
        "analytics.heat_6h": None,
        "analytics.heat_24h": None,
    }
    runner = FakeRunner(
        NOW_HOUR,
        tables,
        ingest={slot: OLD_INGEST_S for slot in seeded},
    )
    await promote_cascade(runner)
    assert set(runner.tables["analytics.heat_1h"]) == set()  # hour incomplete
    runner.ingest[missing] = NOW_HOUR - 2 * DAY + 60  # the first report
    results = await promote_cascade(runner)
    assert all(r.error is None for r in results)
    assert set(runner.tables["analytics.heat_15m"]) == set(seeded + [missing])
    assert set(runner.tables["analytics.heat_1h"]) == {hour}
    # the hour consumed the raw tick's version for its last parent (tick 1
    # spent one version on an empty catch-up insert that wrote nothing)
    assert runner.tables["analytics.heat_1h"][hour] == (
        OLD_VER_MS + 3,
        OLD_VER_MS + 2,
    )


@pytest.mark.asyncio
async def test_backlog_refresh_stays_below_the_watermark() -> None:
    # a 29h backlog: reports exist for 117 unpromoted slots between the
    # watermark and the horizon, more than the 96-slot catch-up cap. The
    # tick must insert exactly the 96 oldest slots (the capped edge). The
    # below-watermark no-version rule must not pull any newer slot forward:
    # without the guard, the refresh would grab all 117 and the capped edge
    # would move past skipped middle slots.
    watermark_slot = NOW_HOUR - 30 * HOUR
    horizon_start = NOW_HOUR - 2700
    ahead = range(watermark_slot + 900, horizon_start + 900, 900)
    assert len(ahead) > 96  # the backlog exceeds the cap: the guard matters
    tables = {
        "analytics.heat_15m": _contiguous(NOW_HOUR - 3 * DAY, watermark_slot, 900),
        "analytics.heat_1h": None,
        "analytics.heat_6h": None,
        "analytics.heat_24h": None,
    }
    runner = FakeRunner(NOW_HOUR, tables)
    for slot in ahead:
        runner.ingest[slot] = OLD_INGEST_S  # reports exist, no version yet
    await promote_cascade(runner)
    inserted = _slot_list(_inserts(runner, "analytics.heat_15m")[-1])
    assert inserted == set(
        range(watermark_slot + 900, watermark_slot + 900 + 96 * 900, 900)
    )


@pytest.mark.asyncio
async def test_content_mismatch_refreshes_masked_bucket() -> None:
    # a repair that commits with a lower version than a tick already
    # consumed leaves max(parent _ver) <= _src_ver: the version rule sees a
    # fresh bucket and skips it. The report-count rule still reconciles the
    # bucket to its parents.
    tables = {
        "analytics.heat_15m": _contiguous(NOW_HOUR - 3 * DAY, NOW_HOUR - 900, 900),
        "analytics.heat_1h": _child_contiguous(
            NOW_HOUR - 3 * DAY, NOW_HOUR - 3600, HOUR
        ),
        "analytics.heat_6h": _child_contiguous(
            NOW_HOUR - 3 * DAY - 7200, NOW_HOUR - 21600, 21600
        ),
        "analytics.heat_24h": _child_contiguous(
            NOW_HOUR - 223200, NOW_HOUR - 136800, DAY
        ),
    }
    runner = FakeRunner(NOW_HOUR, tables)
    bucket = NOW_HOUR - 7200
    runner.reports["analytics.heat_1h"][bucket] = 99  # the masked divergence
    await promote_cascade(runner)
    assert runner.reports["analytics.heat_1h"][bucket] == 4  # reconciled
    assert _inserts(runner, "analytics.heat_1h")
    assert not _inserts(runner, "analytics.heat_15m")


@pytest.mark.asyncio
async def test_error_short_circuits_cascade() -> None:
    runner = FakeRunner(NOW_HOUR, _all_empty(), ingest=_first_run_ingest())
    original_execute = runner.execute

    async def execute(sql: str) -> Exception | None:
        error = await original_execute(sql)
        if error is None and "INSERT INTO analytics.heat_1h" in sql:
            return RuntimeError("boom")
        return error

    runner.execute = execute  # type: ignore[method-assign]
    results = await promote_cascade(runner)
    assert results[1].error is not None
    assert not _inserts(runner, "analytics.heat_6h")
    assert not _inserts(runner, "analytics.heat_24h")


def test_complete_child_slots_skip_gap_buckets() -> None:
    # outage gap: parent slots exist for 00:00-01:45 and 06:00-07:45 but not
    # for 02:00-05:45 -- the 2h buckets on both sides of the gap are complete
    # and promotable, while the 2h bucket spanning the gap is partial and
    # would otherwise hide an undercount
    source = {h * HOUR for h in (0, 1, 6, 7)}
    complete = complete_child_slots(
        source, parent_grain_seconds=HOUR, child_grain_seconds=2 * HOUR
    )
    assert complete == [0, 6 * HOUR]


def test_complete_child_slots_skip_partial_edges() -> None:
    # a single parent slot at :15 within the hour: the hour slot [13:00, 14:00)
    # is partial -> nothing is promotable at any grain
    source = {NOW_HOUR - 900}
    assert (
        complete_child_slots(source, parent_grain_seconds=900, child_grain_seconds=3600)
        == []
    )
    assert (
        complete_child_slots(
            source, parent_grain_seconds=900, child_grain_seconds=21600
        )
        == []
    )
