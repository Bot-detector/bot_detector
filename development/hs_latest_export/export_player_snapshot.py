# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "asyncmy==0.2.17",
#     "cryptography>=50.0.2,<51",
#     "orjson>=3.11.8,<4",
#     "polars>=1.33,<3",
#     "pyarrow>=21,<30",
#     "pydantic-settings>=2.7,<3",
#     "sqlalchemy==2.0.44",
# ]
# ///
import argparse
import asyncio
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import AsyncIterator

import orjson
import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

DEFAULT_OUTPUT = Path(__file__).parent / "out" / "players_latest.parquet"

# keyset pagination: each batch is a short PK range scan + two PK joins.
# plain SELECTs under AUTOCOMMIT are InnoDB non-locking (MVCC) reads, so
# writers are never blocked and no read view / undo history is held across
# batches.
_PLAYER_QUERY = """
select
    pl.id as player_id,
    pl.name as player_name,
    pl.created_at,
    pl.updated_at,
    pl.possible_ban,
    pl.confirmed_ban,
    pl.confirmed_player,
    pl.label_id,
    l.label,
    pl.label_jagex,
    hdl.scrape_date,
    hdl.skills,
    hdl.activities
from Players pl
join highscore_data_latest hdl on hdl.player_id = pl.id
left join Labels l on l.id = pl.label_id
where pl.id > :last_id
"""
_PAGINATION = "order by pl.id asc limit :batch_size"
BATCH_SQL = text(_PLAYER_QUERY + _PAGINATION)
BOUNDED_BATCH_SQL = text(_PLAYER_QUERY + "and pl.id < :max_id\n" + _PAGINATION)

MAX_EXECUTION_TIME_SQL = text("set session max_execution_time = :ms")

# pin the session to READ COMMITTED: with AUTOCOMMIT every SELECT is a
# single-statement transaction, so this only documents the per-statement
# snapshot semantics — but it keeps them correct even if autocommit is
# ever dropped.
READ_COMMITTED_SQL = text("set session transaction isolation level read committed")

# canonical column names mirror HighScoreStruct fields in
# components/bot_detector/event_queue/structs/data_to_predict.py (skills
# first, then activities); the display-name -> field mapping below mirrors
# ACTIVITY_NAME_TO_FIELD in the same brick, which the worker_hiscore adapter
# applies via map_highscore_keys. "overall" is not part of HighScoreStruct
# and is dropped, like the model does.
SKILL_COLUMNS: list[str] = [
    "attack",
    "defence",
    "strength",
    "hitpoints",
    "ranged",
    "prayer",
    "magic",
    "cooking",
    "woodcutting",
    "fletching",
    "fishing",
    "firemaking",
    "crafting",
    "smithing",
    "mining",
    "herblore",
    "agility",
    "thieving",
    "slayer",
    "farming",
    "runecraft",
    "hunter",
    "construction",
]

ACTIVITY_COLUMNS: list[str] = [
    "lms_rank",
    "soul_wars_zeal",
    "cs_all",
    "cs_beginner",
    "cs_easy",
    "cs_medium",
    "cs_hard",
    "cs_elite",
    "cs_master",
    "abyssal_sire",
    "alchemical_hydra",
    "barrows_chests",
    "bryophyta",
    "callisto",
    "cerberus",
    "chambers_of_xeric",
    "chambers_of_xeric_challenge_mode",
    "chaos_elemental",
    "chaos_fanatic",
    "commander_zilyana",
    "corporeal_beast",
    "crazy_archaeologist",
    "dagannoth_prime",
    "dagannoth_rex",
    "dagannoth_supreme",
    "deranged_archaeologist",
    "general_graardor",
    "giant_mole",
    "grotesque_guardians",
    "hespori",
    "kalphite_queen",
    "king_black_dragon",
    "kraken",
    "kreearra",
    "kril_tsutsaroth",
    "mimic",
    "nex",
    "nightmare",
    "phosanis_nightmare",
    "obor",
    "sarachnis",
    "scorpia",
    "skotizo",
    "tempoross",
    "the_gauntlet",
    "the_corrupted_gauntlet",
    "theatre_of_blood",
    "theatre_of_blood_hard",
    "thermonuclear_smoke_devil",
    "tombs_of_amascut",
    "tombs_of_amascut_expert",
    "tzkal_zuk",
    "tztok_jad",
    "venenatis",
    "vetion",
    "vorkath",
    "wintertodt",
    "zalcano",
    "zulrah",
]

HIGHSCORE_COLUMNS: list[str] = SKILL_COLUMNS + ACTIVITY_COLUMNS

# lowercase jagex activity display name -> HighScoreStruct field
ACTIVITY_NAME_TO_FIELD: dict[str, str] = {
    # minigames & competitive
    "clue scrolls (all)": "cs_all",
    "clue scrolls (beginner)": "cs_beginner",
    "clue scrolls (easy)": "cs_easy",
    "clue scrolls (medium)": "cs_medium",
    "clue scrolls (hard)": "cs_hard",
    "clue scrolls (elite)": "cs_elite",
    "clue scrolls (master)": "cs_master",
    "lms - rank": "lms_rank",
    "soul wars zeal": "soul_wars_zeal",
    # bosses
    "abyssal sire": "abyssal_sire",
    "alchemical hydra": "alchemical_hydra",
    "barrows chests": "barrows_chests",
    "bryophyta": "bryophyta",
    "callisto": "callisto",
    "cerberus": "cerberus",
    "chambers of xeric": "chambers_of_xeric",
    "chambers of xeric: challenge mode": "chambers_of_xeric_challenge_mode",
    "chaos elemental": "chaos_elemental",
    "chaos fanatic": "chaos_fanatic",
    "commander zilyana": "commander_zilyana",
    "corporeal beast": "corporeal_beast",
    "crazy archaeologist": "crazy_archaeologist",
    "dagannoth prime": "dagannoth_prime",
    "dagannoth rex": "dagannoth_rex",
    "dagannoth supreme": "dagannoth_supreme",
    "deranged archaeologist": "deranged_archaeologist",
    "general graardor": "general_graardor",
    "giant mole": "giant_mole",
    "grotesque guardians": "grotesque_guardians",
    "hespori": "hespori",
    "kalphite queen": "kalphite_queen",
    "king black dragon": "king_black_dragon",
    "kraken": "kraken",
    "kree'arra": "kreearra",
    "k'ril tsutsaroth": "kril_tsutsaroth",
    "mimic": "mimic",
    "nex": "nex",
    "nightmare": "nightmare",
    "phosani's nightmare": "phosanis_nightmare",
    "obor": "obor",
    "sarachnis": "sarachnis",
    "scorpia": "scorpia",
    "skotizo": "skotizo",
    "tempoross": "tempoross",
    "the gauntlet": "the_gauntlet",
    "the corrupted gauntlet": "the_corrupted_gauntlet",
    "theatre of blood": "theatre_of_blood",
    "theatre of blood: hard mode": "theatre_of_blood_hard",
    "thermonuclear smoke devil": "thermonuclear_smoke_devil",
    "tombs of amascut": "tombs_of_amascut",
    "tombs of amascut: expert mode": "tombs_of_amascut_expert",
    "tzkal-zuk": "tzkal_zuk",
    "tztok-jad": "tztok_jad",
    "venenatis": "venenatis",
    "vet'ion": "vetion",
    "vorkath": "vorkath",
    "wintertodt": "wintertodt",
    "zalcano": "zalcano",
    "zulrah": "zulrah",
}

BASE_SCHEMA: pl.Schema = pl.Schema(
    {
        "player_id": pl.Int64,
        "player_name": pl.String,
        "created_at": pl.Datetime("us"),
        "updated_at": pl.Datetime("us"),
        "possible_ban": pl.Boolean,
        "confirmed_ban": pl.Boolean,
        "confirmed_player": pl.Boolean,
        "label_id": pl.Int64,
        "label": pl.String,
        "label_jagex": pl.Int64,
        "scrape_date": pl.Date,
    }
)

EXPANDED_SCHEMA: pl.Schema = pl.Schema({c: pl.Int64 for c in HIGHSCORE_COLUMNS})

PL_SCHEMA: pl.Schema = pl.Schema(
    list(BASE_SCHEMA.items()) + list(EXPANDED_SCHEMA.items())
)

EXPANDED_NAMES: frozenset[str] = frozenset(HIGHSCORE_COLUMNS)

BOOL_COLUMNS = ["possible_ban", "confirmed_ban", "confirmed_player"]


class Settings(BaseSettings):
    DATABASE_URL: str

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class Args:
    def __init__(self, raw: argparse.Namespace) -> None:
        self.output: Path = raw.output
        self.batch_size: int = raw.batch_size
        self.sleep_seconds: float = raw.sleep
        self.start_after_id: int = raw.start_after_id
        self.max_id: int | None = raw.max_id
        self.max_batches: int | None = raw.max_batches
        self.max_execution_time_ms: int = raw.max_execution_time_ms
        self.append: bool = raw.append


def parse_args() -> Args:
    parser = argparse.ArgumentParser(
        description="Export Players x highscore_data_latest x Labels to one parquet file"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"parquet file to write (default: {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=50_000,
        help="rows per query / parquet row group (default: 50000)",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=0.0,
        help="seconds to sleep between batches, to throttle load on the db",
    )
    parser.add_argument(
        "--start-after-id",
        type=int,
        default=0,
        help="resume: first Players.id to read (exclusive)",
    )
    parser.add_argument(
        "--max-id",
        type=int,
        default=None,
        help="stop after this Players.id (exclusive)",
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=None,
        help="stop after n batches (testing)",
    )
    parser.add_argument(
        "--max-execution-time-ms",
        type=int,
        default=300_000,
        help="per-query guard via max_execution_time, 0 disables (default: 300000)",
    )
    parser.add_argument(
        "--append",
        action="store_true",
        help="stream the existing output file into the new one and add the "
        "new rows, instead of replacing it on success",
    )
    args = Args(parser.parse_args())
    if args.batch_size < 1:
        parser.error("--batch-size must be positive")
    return args


def normalize_highscore_key(name: str) -> str:
    key = name.strip().lower()
    return ACTIVITY_NAME_TO_FIELD.get(key, key)


def normalize_highscore(raw: object) -> dict[str, int]:
    """Decodes one skills/activities JSON column into normalized fields.

    Keys are lowercased and mapped through ACTIVITY_NAME_TO_FIELD, so legacy
    mixed-case rows land in the same columns as new rows. Unknown names are
    dropped, matching how HighScoreStruct ignores unknown keys.
    """
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, (str, bytes)):
        try:
            data = orjson.loads(raw)
        except orjson.JSONDecodeError:
            return {}
    else:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, int] = {}
    for name, value in data.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        key = normalize_highscore_key(str(name))
        if key in EXPANDED_NAMES:
            out[key] = int(value)
    return out


def expand_highscore(row: dict) -> dict[str, int]:
    merged = normalize_highscore(row.get("skills"))
    merged.update(normalize_highscore(row.get("activities")))
    return merged


async def fetch_batch(
    conn: AsyncConnection, last_id: int, batch_size: int, max_id: int | None
) -> list[dict]:
    params = {"last_id": last_id, "batch_size": batch_size}
    query = BATCH_SQL
    if max_id is not None:
        query = BOUNDED_BATCH_SQL
        params["max_id"] = max_id
    result = await conn.execute(query, params)
    rows = result.mappings().all()
    return [dict(row) for row in rows]


def rows_to_frame(rows: list[dict]) -> pl.DataFrame:
    base = pl.DataFrame(rows, schema=BASE_SCHEMA, strict=False)
    expanded = pl.DataFrame(
        [expand_highscore(row) for row in rows],
        schema=EXPANDED_SCHEMA,
        strict=False,
    )
    df = pl.concat([base, expanded], how="horizontal")
    df = df.with_columns(pl.col(BOOL_COLUMNS).cast(pl.Boolean))
    return df.select(list(PL_SCHEMA))


async def iter_batches(
    conn: AsyncConnection, args: Args
) -> AsyncIterator[pl.DataFrame]:
    last_id = args.start_after_id
    batch_no = 0
    started = time.monotonic()
    rows_total = 0
    while True:
        if args.max_batches is not None and batch_no >= args.max_batches:
            break
        rows = await fetch_batch(conn, last_id, args.batch_size, args.max_id)
        if not rows:
            break
        last_id = rows[-1]["player_id"]
        rows_total += len(rows)
        batch_no += 1
        elapsed = time.monotonic() - started
        rate = rows_total / elapsed if elapsed > 0 else 0.0
        print(
            f"batch {batch_no}: +{len(rows)} rows, last_id={last_id}, "
            f"total={rows_total}, {rate:,.0f} rows/s",
            flush=True,
        )
        yield rows_to_frame(rows)
        if len(rows) < args.batch_size:
            break
        if args.sleep_seconds > 0:
            await asyncio.sleep(args.sleep_seconds)
    elapsed = time.monotonic() - started
    print(
        f"done: {rows_total} rows in {batch_no} batches ({elapsed:,.1f}s)", flush=True
    )


def copy_existing(source: Path, writer: pq.ParquetWriter, schema: pa.Schema) -> int:
    """Streams an existing parquet file into the new writer.

    Parquet cannot be appended in place: the readable footer is only written
    on close. Copying the row groups through a temp file is the append.
    """
    reader = pq.ParquetFile(source)
    if set(reader.schema_arrow.names) != set(schema.names):
        raise ValueError(
            f"{source} does not match the current export schema "
            "(pre-expansion file?); write to a fresh --output instead"
        )
    rows = 0
    for group in range(reader.num_row_groups):
        table = reader.read_row_group(group).select(schema.names)
        writer.write_table(table)
        rows += table.num_rows
    return rows


async def run_export(
    conn: AsyncConnection, args: Args, compression: str
) -> tuple[int, int]:
    """Writes batches to a temp file and atomically replaces the output.

    The existing output is only touched after the new file is complete, so a
    failed run leaves the previous file intact. Returns (rows_copied_from_existing,
    rows_written).
    """
    if args.max_execution_time_ms > 0:
        await conn.execute(MAX_EXECUTION_TIME_SQL, {"ms": args.max_execution_time_ms})
    await conn.execute(READ_COMMITTED_SQL)
    arrow_schema = rows_to_frame([]).to_arrow().schema
    args.output.parent.mkdir(parents=True, exist_ok=True)
    rows_existing = 0
    rows_written = 0
    with TemporaryDirectory(dir=args.output.parent, prefix=".export-") as directory:
        tmp = Path(directory) / "snapshot.parquet"
        with pq.ParquetWriter(tmp, arrow_schema, compression=compression) as writer:
            if args.append and args.output.exists():
                rows_existing = copy_existing(args.output, writer, arrow_schema)
                print(f"appending to {args.output}: +{rows_existing:,} existing rows")
            async for frame in iter_batches(conn, args):
                writer.write_table(frame.to_arrow())
                rows_written += len(frame)
        tmp.replace(args.output)
    return rows_existing, rows_written


async def main_async(args: Args, database_url: str) -> None:
    engine = create_async_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=1,
        max_overflow=0,
        isolation_level="AUTOCOMMIT",
    )
    try:
        async with engine.connect() as conn:
            rows_existing, rows_written = await run_export(
                conn, args, compression="zstd"
            )
    except SQLAlchemyError as exc:
        print(f"export failed at/after player_id > {args.start_after_id}: {exc}")
        raise SystemExit(1) from exc
    finally:
        await engine.dispose()
    size_mb = args.output.stat().st_size / 1e6
    if rows_existing:
        print(
            f"appended {rows_written:,} rows to {args.output} "
            f"(+{rows_existing:,} existing, {size_mb:,.1f} MB)"
        )
    else:
        print(f"wrote {rows_written:,} rows to {args.output} ({size_mb:,.1f} MB)")


def main() -> None:
    parsed = parse_args()
    settings = Settings()
    asyncio.run(main_async(parsed, settings.DATABASE_URL))


if __name__ == "__main__":
    main()
