from dataclasses import dataclass

# The raw layer's per-tick catch-up cap: a fresh install backfills this much
# history per tick (oldest-first), and a caught-up layer never rescans more
# than this span behind its watermark.
RAW_BACKFILL_SECONDS = 24 * 3600


@dataclass(frozen=True)
class LayerSpec:
    """One cascade layer: the scheduling facts the job needs.

    The SQL for reading and writing each table lives in the clickhouse
    component's per-table repositories (bot_detector.clickhouse.heat_*); a
    spec carries only what selection and scheduling need. rerun_seconds is
    how far back behind the watermark late arrivals are worth re-running
    (measured p99.9 lands ~3.9h after the slot, hence 4h on the raw layer).
    backfill_seconds caps how much history one tick may catch up. Grain
    facts are shared with the repositories' baked SQL; keep them in sync.
    """

    name: str
    table: str
    source_table: str | None  # parent heat table; None for the raw layer
    grain_seconds: int
    parent_grain_seconds: int | None
    slots_per_bucket: int
    rerun_seconds: int
    backfill_seconds: int
    is_raw: bool = False


LAYERS: tuple[LayerSpec, ...] = (
    LayerSpec(
        name="15m",
        table="analytics.heat_15m",
        source_table=None,
        grain_seconds=900,
        parent_grain_seconds=None,
        slots_per_bucket=1,
        rerun_seconds=4 * 3600,
        backfill_seconds=RAW_BACKFILL_SECONDS,
        is_raw=True,
    ),
    LayerSpec(
        name="1h",
        table="analytics.heat_1h",
        source_table="analytics.heat_15m",
        grain_seconds=3600,
        parent_grain_seconds=900,
        slots_per_bucket=4,
        rerun_seconds=21600,
        backfill_seconds=86400,
    ),
    LayerSpec(
        name="6h",
        table="analytics.heat_6h",
        source_table="analytics.heat_1h",
        grain_seconds=21600,
        parent_grain_seconds=3600,
        slots_per_bucket=6,
        rerun_seconds=86400,
        backfill_seconds=172800,
    ),
    LayerSpec(
        name="24h",
        table="analytics.heat_24h",
        source_table="analytics.heat_6h",
        grain_seconds=86400,
        parent_grain_seconds=21600,
        slots_per_bucket=4,
        rerun_seconds=259200,
        backfill_seconds=345600,
    ),
)
