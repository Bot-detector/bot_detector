from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
import polars as pl
from sklearn.cluster import MiniBatchKMeans
from threadpoolctl import threadpool_limits

from recipe_data import BUCKETS, RAW, SEED, matrix, scan_splits

Population = Literal["pooled", "legitimate", "banned"]
TRAIN_STATUSES = {"pooled": [0, 1], "legitimate": [0], "banned": [1]}
SKILL_COUNT = 23


@dataclass(frozen=True)
class ClusterRecipe:
    splits: str = "out/recipe-demo/splits"
    level_bucket: int = 1
    population: Population = "pooled"
    n_clusters: int = 6
    max_training: int = 40_000
    seed: int = SEED


@dataclass(frozen=True)
class ClusterFit:
    train: np.ndarray
    validation: np.ndarray
    validation_status: np.ndarray
    model: MiniBatchKMeans
    validation_groups: np.ndarray


def cluster_features(gameplay: np.ndarray) -> np.ndarray:
    xp = gameplay[:, :SKILL_COUNT]
    shares = xp / np.maximum(xp.sum(axis=1, keepdims=True), 1)
    return np.column_stack((np.log1p(gameplay), 15 * shares))


def fit_kmeans(features: np.ndarray, recipe: ClusterRecipe) -> MiniBatchKMeans:
    if recipe.n_clusters < 2 or len(features) < recipe.n_clusters:
        raise ValueError("Choose at least two clusters and enough training players.")
    with threadpool_limits(limits=2):
        model = MiniBatchKMeans(
            n_clusters=recipe.n_clusters,
            random_state=recipe.seed,
            n_init=3,
            batch_size=1024,
        ).fit(features)
    if np.unique(model.labels_).size != recipe.n_clusters:
        raise ValueError("A cluster is empty. Try a smaller number of clusters.")
    return model


def fit_bucket(recipe: ClusterRecipe) -> ClusterFit:
    """Learn from confirmed training players and route all validation gameplay."""
    if recipe.level_bucket not in BUCKETS or recipe.population not in TRAIN_STATUSES:
        raise ValueError("Choose a valid bucket and a supported training population.")
    rows = scan_splits(Path(recipe.splits), (recipe.level_bucket,))
    train = (
        rows.filter(
            (pl.col("split") == 0)
            & pl.col("status").is_in(TRAIN_STATUSES[recipe.population])
        )
        .select(RAW)
        .collect()
    )
    sampled = train.sample(
        n=min(recipe.max_training, train.height), seed=recipe.seed, shuffle=True
    )
    validation = (
        rows.filter((pl.col("split") == 1) & pl.col("status").is_in([0, 1, 2]))
        .select("status", *RAW)
        .collect()
    )
    if not validation["status"].is_in([0, 1]).any():
        raise ValueError("Choose a bucket with confirmed validation players.")

    train_raw, validation_raw = matrix(sampled), matrix(validation)
    model = fit_kmeans(cluster_features(train_raw), recipe)
    with threadpool_limits(limits=2):
        groups = model.predict(cluster_features(validation_raw))
    return ClusterFit(
        train_raw, validation_raw, validation["status"].to_numpy(), model, groups
    )
