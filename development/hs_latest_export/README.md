# Export the player snapshot

`export_player_snapshot.py` joins `Players`, `highscore_data_latest` and `Labels` into one Parquet file for offline research. The output contains `player_id`, three Boolean label flags, 23 skill XP columns, 59 activity columns and source metadata. The [preparation notebook](../cluster_analysis/01_prepare_snapshot.ipynb) reads it locally and limits model inputs to gameplay.

## Run from this directory

Set `DATABASE_URL` in your environment or a local `.env` file to the authorized MySQL connection using the `mysql+asyncmy` driver. The script declares its Python 3.12 dependencies inline. Use a short export to verify connectivity and schema first.

```sh
cd development/hs_latest_export
uv run --script export_player_snapshot.py --max-batches 2 --output out/players_sample.parquet
uv run --script export_player_snapshot.py
```

The full command writes `out/players_latest.parquet`, the default source in notebook 01. A successful export replaces the selected output path. Use `--output out/another_snapshot.parquet` to keep multiple snapshots. Generated files under `out/` are ignored by Git.

## Export behavior

- Each exported row requires latest hiscores and carries the flags and `label_id` stored on `Players`. The `label` description is null when the ID has no matching row in `Labels`.
- Queries use an ordered player-ID cursor. `--start-after-id` gives an exclusive lower bound and `--max-id` gives an exclusive upper bound.
- The exporter uses one connection and writes one Parquet row group per batch. Use `--batch-size` and `--sleep` to control the workload. Each batch reads the state available to that query, so the file may span updates made during export.
- With `--append`, the script copies the existing file into the new output before writing additional rows. Use the last exported player ID with `--start-after-id` to avoid overlap. A failed export leaves the previous file available.
