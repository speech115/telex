# Telex Tear Models

Optional model-based tests driven by [Anomaly's Tear](https://github.com/anomalyco/tear) over host protocol v4 (`tools/tear/host.py`).
They use no extra Python dependencies and never talk to real Telegram accounts. `tests/test_tear.py` takes a few short walks
through each model without `tear`, so the usual tests tell when a model no longer fits the code.

## Prerequisites

Install the `tear` CLI (`npm install -g @anomaly/tear`).

## Running

Run every model:

```sh
tear test --host "uv run python tools/tear/run.py" --runs 200
```

Run a single model:

```sh
tear test --host "uv run python tools/tear/run.py" --test local-joint-concurrent --runs 200
tear test --host "uv run python tools/tear/run.py" --test local-joint-once-flags --runs 200
tear test --host "uv run python tools/tear/run.py" --test clone-ledger-sync --runs 500
tear test --host "uv run python tools/tear/run.py" --test events-webhook-delivery --runs 500
tear test --host "uv run python tools/tear/run.py" --test memory-spans-fts --runs 500
```

Verify that a model catches its planted bug and replays deterministically:

```sh
tear test --host "uv run python tools/tear/run.py" --test clone-ledger-sync --plant-bug
tear test --host "uv run python tools/tear/run.py" --test clone-ledger-sync --plant-bug --replay <token> --twice
```
