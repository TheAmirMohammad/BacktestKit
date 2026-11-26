# 0003: Conservative, explicit fill model

## Status
Accepted

## Context
Most "amazing" backtests come from fills that could not have happened: filling at the signal
bar's close, limit orders filling on a touch, unlimited size at any volume.

## Decision
- Market orders fill at the open of the first eligible bar, plus slippage (`none`, `fixed_bps`,
  or `volume_impact` = bps x qty / bar volume, i.e. linear in participation).
- Limit orders fill only on trade-through by default (buy needs `low < limit`); if the bar opens
  through the limit, the fill is at the open. `limit_fill: touch` is available but opt-in.
- Fills are capped at `participation` x bar volume; the remainder rolls to later bars until
  `order_ttl_bars` expires it.
- Fees: `fee_bps` with a `min_fee`.
- Buys are shrunk to available cash; shorts are refused unless `allow_short`.
Every report prints these assumptions next to the results.

## Consequences
Results are pessimistic relative to naive backtests, which is the point. No order book, no queue
position, no borrow cost for shorts.
