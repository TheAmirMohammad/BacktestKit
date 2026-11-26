# 0004: Reproducible run records and replay

## Status
Accepted

## Context
A backtest number is only worth something if someone else can get the same number.

## Decision
Each run record stores the full validated config, the SHA-256 of the bar data actually used,
the code version (hash of the package sources), the seed, and the SHA-256 of the canonical
result (fills, equity curve). `backtestkit replay run.json` re-runs from the record and compares
hashes. The API persists the same record (SQLite by default, Postgres in compose).

## Consequences
Any change to engine code changes the code version, so replay reports which input differed.
Results are deterministic only for the same Python major version of floating-point metrics;
fills and equity are integers and are bit-exact.
