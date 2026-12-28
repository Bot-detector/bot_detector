from dataclasses import dataclass
from types import ModuleType

from bot_detector.clickhouse import heat_15m, heat_1h, heat_6h, heat_24h
from bot_detector.clickhouse.client import ClickHouseClient
from bot_detector.job_heat_rollup.layers import LAYERS, LayerSpec

# per-table repositories from the clickhouse component, keyed by table
REPOSITORIES: dict[str, ModuleType] = {
    heat_15m.TABLE: heat_15m,
    heat_1h.TABLE: heat_1h,
    heat_6h.TABLE: heat_6h,
    heat_24h.TABLE: heat_24h,
}

_NOW = "SELECT toUnixTimestamp(now()) FORMAT TSV"


@dataclass(frozen=True)
class LayerResult:
    layer: LayerSpec
    slots: list[int] | None  # source slot starts the insert filtered on
    error: Exception | None = None


def floor_epoch(epoch: int, grain_seconds: int) -> int:
    return epoch - epoch % grain_seconds


def horizon_bounds(
    now_epoch: int, margin_seconds: int, grain_seconds: int
) -> tuple[int, int]:
    """(newest eligible slot start, exclusive end boundary).

    A slot is eligible once it has fully closed and aged past the
    completeness margin: slot_start + grain <= now - margin.
    """
    end = (
        floor_epoch(now_epoch - margin_seconds - grain_seconds, grain_seconds)
        + grain_seconds
    )
    return end - grain_seconds, end


def complete_child_slots(
    source_slots: set[int],
    parent_grain_seconds: int,
    child_grain_seconds: int,
) -> list[int]:
    """Child-grain slots whose parent slots are ALL available.

    A child slot with any missing parent slot (an outage gap, or partial
    coverage at the oldest edge) is skipped: recomputing it would publish a
    partial bucket as complete. The check carries gaps through the cascade,
    so an outage hole never hides inside a coarser bucket.
    """
    if not source_slots:
        return []
    span_min = floor_epoch(min(source_slots), child_grain_seconds)
    span_max = max(source_slots)
    complete: list[int] = []
    slot = span_min
    while slot <= span_max:
        required = range(slot, slot + child_grain_seconds, parent_grain_seconds)
        if all(candidate in source_slots for candidate in required):
            complete.append(slot)
        slot += child_grain_seconds
    return complete


def _required_slots(bucket: int, layer: LayerSpec) -> set[int]:
    """Parent-slot starts of one child bucket."""
    if layer.parent_grain_seconds is None:
        raise ValueError(f"layer {layer.name} has no parent grain")
    return set(range(bucket, bucket + layer.grain_seconds, layer.parent_grain_seconds))


def _int_or_raise(value: str | None | Exception) -> int | None:
    if isinstance(value, Exception):
        raise value
    if value is None:
        return None
    return int(value)


def _int_rows_or_raise(rows: list[list[str]] | Exception) -> list[tuple[int, int, int]]:
    """Three integer fields per row: (key, version, report count)."""
    if isinstance(rows, Exception):
        raise rows
    return [(int(row[0]), int(row[1]), int(row[2])) for row in rows]


def _pair_rows_or_raise(rows: list[list[str]] | Exception) -> list[tuple[int, int]]:
    if isinstance(rows, Exception):
        raise rows
    return [(int(row[0]), int(row[1])) for row in rows]


async def _promote_raw(
    runner: ClickHouseClient, repository: ModuleType, layer: LayerSpec, slots: list[int]
) -> LayerResult:
    error = await repository.promote_slots(runner, slots)
    return LayerResult(layer=layer, slots=slots, error=error)


async def _promote_raw_layer(
    runner: ClickHouseClient,
    repository: ModuleType,
    layer: LayerSpec,
    now_epoch: int,
    margin_seconds: int,
) -> LayerResult:
    """Clock-driven eligibility, ingest-driven refresh.

    New slots are a pure function of ClickHouse's clock: a quiet period
    still advances the horizon, so a slot can never be stranded waiting for
    new data. On top of that, a slot is refreshed when a report was
    ingested after the slot's last promotion (late arrivals), bounded by
    the rerun lookback. A slot at or below the watermark whose first
    report arrived after the slot closed has no stored version; the same
    lookback promotes it. A tick with none of these issues zero statements.
    """
    watermark = _int_or_raise(await repository.watermark(runner))
    horizon_start, horizon_end = horizon_bounds(
        now_epoch, margin_seconds, layer.grain_seconds
    )
    if watermark is None:
        # fresh install: backfill the newest backfill window, oldest-first
        window_start = horizon_end - layer.backfill_seconds
        stamp_rows = _pair_rows_or_raise(
            await repository.slot_ingest(runner, window_start, horizon_end)
        )
        if not stamp_rows:
            return LayerResult(layer=layer, slots=None)  # no reports at all
        return await _promote_raw(
            runner, repository, layer, sorted({slot for slot, _ in stamp_rows})
        )
    first_new = watermark + layer.grain_seconds
    catch_up = list(
        range(first_new, horizon_start + layer.grain_seconds, layer.grain_seconds)
    )
    catch_up = catch_up[: layer.backfill_seconds // layer.grain_seconds]
    # late arrivals: a slot is refreshed when a report was ingested after
    # its last promotion, and a slot with reports but no stored version is
    # promoted outright -- its first report can arrive after the slot
    # closed, and without it the hour can never complete. Both checks are
    # bounded to slots at or below the watermark: slots above it belong to
    # capped oldest-first catch-up, or a backlog would promote everything
    # in one tick and skip middle slots. ingested_at is second precision
    # while _ver is millis: a report ingested during second T stamps
    # T*1000+999, so a same-second race can at worst re-refresh a slot
    # once, never strand a report.
    window_start = max(
        watermark - layer.rerun_seconds, horizon_end - layer.backfill_seconds
    )
    stamps = dict(
        _pair_rows_or_raise(
            await repository.slot_ingest(runner, window_start, horizon_end)
        )
    )
    versions = {
        slot: (ver, reports)
        for slot, ver, reports in _int_rows_or_raise(
            await repository.slot_versions(runner, window_start, horizon_end)
        )
    }
    refreshed = {
        slot
        for slot, ingested in stamps.items()
        if slot <= watermark
        and (slot not in versions or ingested * 1000 + 999 >= versions[slot][0])
    }
    selected = sorted(set(catch_up) | refreshed)
    if not selected:
        return LayerResult(layer=layer, slots=None)
    return await _promote_raw(runner, repository, layer, selected)


async def _promote_chained_layer(
    runner: ClickHouseClient, repository: ModuleType, layer: LayerSpec
) -> LayerResult:
    """Promote buckets that are new or whose parents were revised.

    Each promoted bucket stores _src_ver -- the max parent _ver it consumed.
    Staleness is per bucket: max(parent _ver of the bucket's slots) greater
    than the bucket's _src_ver means one of its inputs changed. A revision
    landing mid-tick therefore surfaces on the next tick regardless of any
    other bucket's writes.
    """
    assert layer.source_table is not None  # chained layers always have a parent
    parent_repository = REPOSITORIES[layer.source_table]
    parent_versions = {
        slot: (ver, reports)
        for slot, ver, reports in _int_rows_or_raise(
            await parent_repository.slot_versions(runner)
        )
    }
    if not parent_versions:
        return LayerResult(layer=layer, slots=None)  # parent empty
    own = {
        bucket: (src_ver, reports)
        for bucket, src_ver, reports in _int_rows_or_raise(
            await repository.bucket_src_ver(runner)
        )
    }
    selected: list[int] = []
    for bucket in complete_child_slots(
        set(parent_versions), layer.parent_grain_seconds or 0, layer.grain_seconds
    ):
        required = _required_slots(bucket, layer)
        fresh = max(parent_versions[slot][0] for slot in required)
        parent_reports = sum(parent_versions[slot][1] for slot in required)
        consumed = own.get(bucket)
        # three refresh triggers, each covering a race the others miss: a
        # new bucket, a parent revision newer than the consumed one, and a
        # report-count mismatch. The count check reconciles repairs that
        # committed with a lower version than a tick already consumed --
        # version order alone can hide their data forever.
        if consumed is None or fresh > consumed[0] or parent_reports != consumed[1]:
            selected.append(bucket)
    if not selected:
        return LayerResult(layer=layer, slots=None)
    # deep catch-up is capped newest-first so the map fills first and the
    # per-tick statement stays bounded; the rest drains over later ticks
    cap = layer.backfill_seconds // layer.grain_seconds
    if len(selected) > cap:
        selected = sorted(selected)[-cap:]
    parent_slots = sorted(
        {slot for bucket in selected for slot in _required_slots(bucket, layer)}
    )
    error = await repository.promote_slots(runner, parent_slots)
    return LayerResult(layer=layer, slots=parent_slots, error=error)


async def promote_cascade(
    runner: ClickHouseClient, margin_seconds: int = 1800
) -> list[LayerResult]:
    """Promote closed slots through the cascade, oldest layer first.

    Slot eligibility derives from ClickHouse's own clock, so the pod clock
    only decides when the job runs, never what gets promoted.
    """
    now_epoch = _int_or_raise(await runner.scalar(_NOW))
    if now_epoch is None:
        raise RuntimeError("ClickHouse returned no server time")
    results: list[LayerResult] = []
    for layer in LAYERS:
        repository = REPOSITORIES[layer.table]
        if layer.is_raw:
            result = await _promote_raw_layer(
                runner, repository, layer, now_epoch, margin_seconds
            )
        else:
            result = await _promote_chained_layer(runner, repository, layer)
        results.append(result)
        if result.error is not None:
            return results
    return results
