# 0001: Bar-by-bar event loop with a causal context

## Status
Accepted

## Context
Vectorised backtests (whole-column pandas operations) are fast but make lookahead easy: one
`shift(-1)` or a signal computed over the full series and the result is fiction. The project goal
is "no future information can leak", which is a property of the engine, not of user discipline.

## Decision
The engine replays bars one at a time. A strategy only sees a `Context` that exposes bars
`0..t` (`history(k)` raises `LookaheadError` for anything past `t`). Orders placed at bar `t` are
eligible no earlier than `t + latency_bars` (>= 1), so a decision can never fill on the bar that
produced it. Orders can only be submitted from inside the strategy hooks.

Because a strategy can still cheat by reaching around the context (engine internals, a closure
holding the full series), every run also does a **prefix re-run check**: the run is repeated on
truncated data `bars[:cut]` at several cut points and the decision log up to each cut must be
identical to the full run's. Any decision that depended on bars after the cut changes, and the
run fails with `LookaheadError`.

## Consequences
- Pure Python loop: tens to hundreds of thousands of bars per second, not millions. Acceptable for
  daily/hourly research; a vectorised fast path is listed as future work.
- The causality check multiplies cost by roughly `1 + cuts/2`; it can be switched off for sweeps
  (`check_causality: false`) and the record says so.
- The check is empirical: a strategy that only cheats on bars never covered by a cut can pass.
  More cuts = stronger check; default is 5.
