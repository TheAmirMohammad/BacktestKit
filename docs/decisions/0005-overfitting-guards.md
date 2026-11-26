# 0005: Sweeps report variant counts; walk-forward keeps an untouched holdout

## Status
Accepted

## Context
Trying 500 parameter combinations and reporting the best is data snooping. The best in-sample
Sharpe of many noise strategies is reliably positive.

## Decision
`sweep` always reports `n_variants` alongside the ranking. `walkforward` splits the data into
rolling train/test folds plus a final holdout (`holdout_frac`, default 20%) that is only touched
once, with the parameter set picked on all pre-holdout data, after all folds are done.

## Consequences
No deflated-Sharpe or multiple-testing correction is applied yet; the variant count is reported
so the reader can discount. Listed as future work.
