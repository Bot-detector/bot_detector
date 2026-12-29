from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import polars as pl

SEED = 271828
BUCKETS = tuple(range(12))
RAW = """
attack defence strength hitpoints ranged prayer magic cooking woodcutting fletching
fishing firemaking crafting smithing mining herblore agility thieving slayer farming
runecraft hunter construction lms_rank soul_wars_zeal cs_all cs_beginner cs_easy
cs_medium cs_hard cs_elite cs_master abyssal_sire alchemical_hydra barrows_chests
bryophyta callisto cerberus chambers_of_xeric chambers_of_xeric_challenge_mode
chaos_elemental chaos_fanatic commander_zilyana corporeal_beast crazy_archaeologist
dagannoth_prime dagannoth_rex dagannoth_supreme deranged_archaeologist
general_graardor giant_mole grotesque_guardians hespori kalphite_queen
king_black_dragon kraken kreearra kril_tsutsaroth mimic nex nightmare
phosanis_nightmare obor sarachnis scorpia skotizo tempoross the_gauntlet
the_corrupted_gauntlet theatre_of_blood theatre_of_blood_hard
thermonuclear_smoke_devil tombs_of_amascut tombs_of_amascut_expert tzkal_zuk
tztok_jad venenatis vetion vorkath wintertodt zalcano zulrah
""".split()
SKILLS = RAW[:23]
_LEVELS = np.arange(1, 127)
XP = np.r_[0, np.cumsum(np.floor(_LEVELS + 300 * 2 ** (_LEVELS / 7))) // 4]

FLAGS = ("confirmed_player", "confirmed_ban", "possible_ban")
SPLIT_COLUMNS = ("player_id", "status", "split", "level_bucket", *RAW)


@dataclass(frozen=True)
class Snapshot:
    players: pl.DataFrame
    source_rows: int
    unique_players: int


def bucket(x: np.ndarray) -> np.ndarray:
    """Map skill XP to the historical progression buckets."""
    # The December calibration used an extra level per skill.
    levels = np.searchsorted(XP[:-1], x[:, : len(SKILLS)], side="right") + 1
    return levels.clip(max=126).sum(axis=1) // 250


def matrix(df: pl.DataFrame) -> np.ndarray:
    return df.select(RAW).to_numpy(order="c")


def scan_splits(directory: Path, buckets: tuple[int, ...] = BUCKETS) -> pl.LazyFrame:
    paths = [directory / f"split_{number}.parquet" for number in buckets]
    missing = [path for path in paths if not path.is_file()]
    if missing:
        raise FileNotFoundError(f"Missing {missing[0]}. Run 01_prepare_snapshot.ipynb.")
    return pl.scan_parquet(paths)


def read_snapshot(path: Path) -> Snapshot:
    """Read the first source row per player before resolving its label."""
    if not path.is_file():
        raise FileNotFoundError(
            f"No snapshot at {path}. Set SNAPSHOT_PATH or use demo mode."
        )
    rows = pl.scan_parquet(path).select("player_id", *FLAGS, *RAW)
    schema = rows.collect_schema()
    if any(schema[name] != pl.Boolean for name in FLAGS):
        raise ValueError("The three input label flags must be Boolean.")
    ids = rows.select("player_id").collect().get_column("player_id")
    if ids.null_count() or not ids.dtype.is_integer():
        raise ValueError("Every source row needs an integer player_id.")
    first = ids.is_first_distinct()
    source_rows = len(ids)
    del ids

    legitimate, banned, possible = [pl.col(name).fill_null(False) for name in FLAGS]
    status = (
        pl.when(legitimate & banned)
        .then(-1)
        .when(legitimate)
        .then(0)
        .when(banned)
        .then(1)
        .when(possible)
        .then(2)
        .otherwise(None)
    )
    parts = []
    offset = 0
    for block in rows.collect_batches(chunk_size=100_000, maintain_order=True):
        keep = first.slice(offset, block.height)
        offset += block.height
        parts.append(
            block.filter(keep)
            .select(
                "player_id",
                status.cast(pl.Int8).alias("status"),
                pl.col(RAW).cast(pl.Float32).fill_null(0),
            )
            .drop_nulls("status")
        )

    if offset != source_rows:
        raise ValueError("The snapshot row count changed while reading it.")
    if not any(len(part) for part in parts):
        raise ValueError("No known players in this snapshot.")
    players = pl.concat(parts)
    if (players["status"] == -1).any():
        raise ValueError(
            "Resolve conflicting confirmed labels before splitting the snapshot."
        )
    return Snapshot(players, source_rows, int(first.sum()))


def split_players(players: pl.DataFrame) -> pl.DataFrame:
    """Assign one reproducible partition per player within each bucket and status."""
    players = players.sort("player_id")
    numbers = []
    for block in players.iter_slices(100_000):
        x = matrix(block)
        if not np.isfinite(x).all() or (x < 0).any():
            raise ValueError("Gameplay values must be finite and nonnegative.")
        numbers.append(bucket(x))
    bins = np.concatenate(numbers)
    status = players["status"].to_numpy()
    splits = np.zeros(len(players), dtype=np.int8)
    for number in BUCKETS:
        rng = np.random.default_rng(SEED + number)
        for label in (0, 1, 2):
            indices = rng.permutation(
                np.flatnonzero((bins == number) & (status == label))
            )
            fifth = len(indices) // 5
            splits[indices[:fifth]] = 1
            splits[indices[fifth : (3 if label == 0 else 2) * fifth]] = 2
    return players.with_columns(level_bucket=bins, split=splits)


def audit_splits(directory: Path) -> pl.DataFrame:
    """Check player uniqueness, partition codes, and gameplay-derived routing."""
    index = (
        scan_splits(directory)
        .select("player_id", "status", "split", "level_bucket")
        .collect()
    )
    if (
        not index.height
        or index["player_id"].null_count()
        or index["player_id"].n_unique() != index.height
    ):
        raise ValueError("Expected one non-null ID per player across all files.")
    for column in ("status", "split"):
        if not set(index[column].unique()).issubset({0, 1, 2}):
            raise ValueError(f"Invalid {column} code.")
    for number in BUCKETS:
        data = scan_splits(directory, (number,)).select("level_bucket", *RAW)
        for block in data.collect_batches(chunk_size=50_000):
            x = matrix(block)
            if not np.isfinite(x).all() or (x < 0).any():
                raise ValueError(f"Invalid gameplay in split_{number}.parquet.")
            if not np.all(bucket(x) == number) or not np.all(
                block["level_bucket"].to_numpy() == number
            ):
                raise ValueError(
                    f"Gameplay bucket differs from split_{number}.parquet."
                )
    return (
        index.group_by("level_bucket", "split", "status")
        .len()
        .sort("level_bucket", "split", "status")
    )


def write_splits(players: pl.DataFrame, directory: Path) -> None:
    """Publish a complete set of Parquet files in a new directory."""
    if directory.exists():
        raise FileExistsError(
            f"Choose a new split directory. {directory} already exists."
        )
    directory.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory.parent, prefix=".prepare-") as staging:
        temporary = Path(staging) / "splits"
        temporary.mkdir(mode=0o700)
        for number in BUCKETS:
            players.filter(pl.col("level_bucket") == number).select(
                SPLIT_COLUMNS
            ).write_parquet(temporary / f"split_{number}.parquet")
        temporary.rename(directory)
