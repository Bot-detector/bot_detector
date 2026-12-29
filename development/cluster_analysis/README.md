# Player classification research cookbook

Follow one player snapshot from raw gameplay through a paired detector comparison. Each notebook starts in a fresh kernel. Run them in order so the models use the same player partitions.

## Find the source

The raw input is `development/hs_latest_export/out/players_latest.parquet` from the repository root. The local export contains 10,783,070 rows and is about 840 MiB. It joins player records, the latest hiscores and labels. It contains private records and is stored locally. The repository includes the [snapshot exporter and setup guide](../hs_latest_export/README.md) to create another export.

If you have a newer export with the same schema, configure its path in notebook 01. If you have no export, use the synthetic walkthrough below. The historical December partitions are in `out/bucket_search/` relative to this directory.

## Run the recipe

| Step | Question | What carries forward |
|---|---|---|
| [01 · Prepare the snapshot](01_prepare_snapshot.ipynb) | How many unique labeled players do we have at each progression level? | Twelve Parquet files with fixed train, calibration and test assignments. |
| [02 · Explore gameplay clusters](02_explore_clusters.ipynb) | Which gameplay patterns recur among players at a similar level? | A cluster configuration to explain, with labels used to describe the groups. |
| [03 · Explain clusters with trees](03_explain_clusters.ipynb) | Can short rules recover the same groups on validation players? | Evidence about which gameplay features explain a group and whether feature reduction preserves the partition. |
| [04 · Train and evaluate](04_train_and_evaluate.ipynb) | Can a candidate improve recall while preserving the strict detector's legitimate-player decisions? | A paired comparison with counts, observed FPR and uncertainty for every level bucket. |

Start Jupyter from this directory. The thread limits keep the full export and model run manageable on a development machine.

```sh
cd development/cluster_analysis
export OMP_NUM_THREADS=2 POLARS_MAX_THREADS=2 OPENBLAS_NUM_THREADS=1
uv run --no-project --python 3.12 \
  --with jupyterlab --with numpy --with polars --with scipy \
  --with scikit-learn==1.7.2 --with lightgbm --with matplotlib \
  jupyter lab --no-browser
```

For the walkthrough, run 01 with `MODE = "demo"` and run 02 and 03 with their default cluster settings. In 04, set `RUN = "demo"`. The synthetic player labels only exercise the workflow.

For research on an export, set `MODE = "snapshot"` in 01 and use the same saved split directory in every later stage. Copy the cluster settings printed in 02 into 03. In 04, set `RUN = "new"` and set `SPLITS_OVERRIDE` if you used a nondefault location. Explore clusters and candidates with training and validation rows. Freeze the candidate and then enable the holdout comparison. Tree F1 measures agreement with cluster assignments. Detector recall and FPR use confirmed labels and report possible-only flags separately.

Use `RUN = "review"` in 04 to read the December results without an export. Use `RUN = "replay"` with the original December split directory to rebuild the historical comparison.

## Decide whether the result is usable

Count newly flagged legitimate players individually. An improvement must add zero and stay below 0.1% observed FPR globally and in each bucket. Report the denominators and one-sided upper bounds, and use 10% prevalence for the precision projection. Missing legitimate examples leave a bucket unevaluated.

On the historical December cohort, Union with the committee caught 642,111 of 732,529 confirmed bans (87.66%). That was 13,650 more than the sampled Strict baseline (628,461 caught) and 11,562 more than Union, the existing models combined (630,549 caught). All three flagged the same 5 of 41,728 legitimate players (0.012%). This cohort informed earlier experiments. Before using the result for production, evaluate a frozen candidate on new, independently labeled players excluded from development.
