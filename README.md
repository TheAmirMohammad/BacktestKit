# BacktestKit

An event-driven backtesting engine that replays market bars one at a time, simulates fills with
fees, slippage, latency and volume limits, keeps the books in integer arithmetic, and records
enough provenance that any run can be replayed bit for bit. The engine is built so a strategy
**cannot** use future data without the run failing, and every report puts results after costs
next to results before costs.

> Results on the bundled synthetic data are demos of the machinery, not evidence that any
> strategy works. Nothing here is financial advice.

## Problem

Most backtests that look great are wrong in one of a few boring ways: the signal peeks at the
next bar, orders fill at prices that never traded, costs are ignored, floats drift, or the "best"
parameter set is the winner of a few hundred tries on the same data. BacktestKit treats each of
those as an engineering problem with a test, not as advice to the user.

| Trap | What the engine does |
| --- | --- |
| Lookahead | Strategy sees only bars `0..t` through a `Context`; orders fill no earlier than `t + latency` (>= 1 bar); every run is re-run on truncated prefixes and must make identical decisions ([ADR 0001](docs/decisions/0001-event-loop-with-causal-context.md)) |
| Impossible fills | Market at next open + slippage; limits need trade-through; size capped by participation x volume; partial fills and expiry ([ADR 0003](docs/decisions/0003-conservative-fill-model.md)) |
| Float drift | Prices, quantities and cash are integers; accounting identities are property-tested ([ADR 0002](docs/decisions/0002-integer-money.md)) |
| Irreproducible numbers | Run record = config + data SHA-256 + code hash + seed + result SHA-256; `replay` re-runs and compares ([ADR 0004](docs/decisions/0004-reproducible-run-records.md)) |
| Data snooping / overfitting | Sweeps report how many variants were tried; walk-forward keeps a final holdout touched once ([ADR 0005](docs/decisions/0005-overfitting-guards.md)) |
| Bad data | Quality checker for gaps, duplicates, non-monotonic time, bad/negative prices, OHLC inconsistencies and jumps; cleaner drops, never invents prices |

## Architecture

```mermaid
flowchart LR
    SRC[Parquet / CSV / FRED CSV<br/>or seeded synthetic generator] --> DQ[Quality check + clean<br/>data.py]
    DQ -->|bars + SHA-256| ENG[Event loop<br/>engine.py]
    ENG -->|Context: bars 0..t only| STRAT[Strategy<br/>initialize / on_bar / on_fill]
    STRAT -->|orders| ENG
    ENG -->|eligible at t+latency| EX[Simulated exchange<br/>fills, fees, slippage, participation]
    EX -->|fills| PF[Portfolio<br/>integer cash, qty, realized, unrealized]
    ENG --> CC[Causality check<br/>prefix re-runs]
    PF --> MET[Metrics net + gross<br/>vs buy and hold]
    MET --> REC[Run record<br/>config, data hash, code hash, seed, result hash]
    REC --> REP[HTML report]
    REC --> DB[(Runs store<br/>SQLite / PostgreSQL)]
    CLI[CLI run / sweep / walkforward / report / replay] --> ENG
    API[FastAPI POST /runs, GET /runs/id] --> ENG
    API --> M[/metrics/] --> P[Prometheus] --> G[Grafana]
```

Modules: `core.py` (integer types), `data.py`, `engine.py`, `strategy.py` (interface + built-ins
`buy_and_hold`, `sma_cross`, `zscore_revert`, `random`), `exchange.py`, `portfolio.py`,
`metrics.py`, `runner.py` (run, replay, sweep, walk-forward), `report.py`, `store.py`, `api.py`,
`cli.py`. Decisions are in [`docs/decisions`](docs/decisions); the API contract is committed in
[`docs/openapi.json`](docs/openapi.json) and checked for drift in CI.

### Writing a strategy

```python
from backtestkit.strategy import Context, Strategy

class Breakout(Strategy):
    def on_bar(self, ctx: Context) -> None:
        closes = ctx.closes(20)            # last 20 closes up to and including bar t
        if len(closes) < 20:
            return
        if ctx.bar.close_f >= max(closes) and ctx.position == 0:
            ctx.target_percent(0.95)       # fills at the next bar's open at the earliest
        elif ctx.bar.close_f <= min(closes) and ctx.position > 0:
            ctx.target_percent(0.0)
```

`ctx.history(k)` with `k` past the current bar raises `LookaheadError`. A strategy that reaches
around the context (engine internals, a precomputed signal over the whole series) is caught by
the prefix re-run check; the tests include both kinds of cheat.

## Quickstart

```bash
uv sync
uv run backtestkit run examples/sma_synthetic.yaml --out runs/sma.json --report runs/sma.html
uv run backtestkit replay runs/sma.json                       # -> identical
uv run backtestkit sweep examples/sweep_sma.yaml              # reports "tried 9 variants"
uv run backtestkit walkforward examples/walkforward_sma.yaml  # rolling folds + untouched holdout
uv run backtestkit check-data data/raw/DCOILWTICO.csv --format fred_csv
uv run backtestkit gen-data data/synth.parquet --kind regime --n 5000 --seed 1   # SYNTHETIC
```

HTTP API (SQLite by default):

```bash
uv run backtestkit serve
curl -XPOST localhost:8000/runs -H 'content-type: application/json' \
  -d '{"data":{"synthetic":{"kind":"regime","n":2000,"seed":42}},"strategy":{"name":"sma_cross"}}'
curl localhost:8000/runs/<id>          # status, metrics (net, gross, buy-and-hold), trades
curl localhost:8000/runs/<id>/report   # HTML report
```

With Docker (API + PostgreSQL + Prometheus + Grafana):

```bash
docker compose up --build   # API :8000, Prometheus :9090, Grafana :3000 (dashboard "BacktestKit")
```

API data paths are confined to `BACKTESTKIT_DATA_DIR`; strategies are looked up by name in a
registry, never imported from user input; configs reject unknown fields.

### Data

- **Synthetic** (`data.synthetic`): seeded random walk, trend, regime-switching and
  mean-reverting generators. Deterministic by seed. Used by tests, examples and benchmarks.
- **Real**: `data/raw/` holds daily FRED series (WTI `DCOILWTICO`, Brent `DCOILBRENTEU`,
  Henry Hub gas `DHHNGSP`), public-domain EIA data via FRED, retrieved 2026-11-18 (last observation 2026-11-11). These are close-only, so
  open = high = low = close and fills happen at the next day's close; there is no volume, so
  participation caps do not apply. The WTI file contains the -37.63 print of 2020-04-20, which
  the cleaner drops as a bad price.

## Tests and benchmarks

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy backtestkit
uv run pytest -q                 # 43 tests
uv run backtestkit openapi --check
```

What the tests pin down:

- **No lookahead**: reading a future bar through the context raises; a strategy reading the
  engine's bar list and a strategy holding a precomputed future signal are both caught by the
  prefix re-run; every built-in strategy passes the check; orders outside hooks are refused.
- **Execution**: market fills at next open, latency, trade-through vs gap fills for limits, TTL
  expiry, partial fills under participation caps, fees and slippage always against the trader,
  cash-limited buys, no accidental shorts.
- **Accounting** (hypothesis, hundreds of random fill sequences): `equity - initial == realized
  + unrealized - fees` exactly; position and cash conservation; flattening realizes everything;
  gross minus net equals total costs; 200k fills with no drift; end-to-end invariants on random
  trading.
- **Reproducibility**: same config -> same result hash; `replay` reports identical, and detects a
  tampered record; seeded random strategy.
- **Data, API, CLI**: quality checks, cleaning, parquet round trip, path-escape rejection, failed
  runs recorded, report shows net next to gross and lists fill assumptions, sweep variant count,
  walk-forward folds disjoint with holdout last, committed OpenAPI matches the app.

Throughput, measured on an Apple M2 Pro, Python 3.12.0, 200,000 synthetic bars, best of 3
(`uv run python benchmarks/bench.py 200000`):

| Run | Bars per second |
| --- | --- |
| engine, `buy_and_hold` | 1,573,282 |
| engine, `sma_cross(10, 50)` | 650,332 |
| engine, `zscore_revert(20)` | 276,507 |
| full run incl. causality check (5 cuts), `sma_cross` | 178,822 |

## Honest limitations

- Single instrument per run, bar data only (no ticks, no order book, no queue position).
- Shorting is allowed but has no borrow cost or margin model.
- The causality check is empirical: it re-runs at a handful of cut points, so a strategy that only
  cheats on bars no cut covers can slip through. More cuts make it stronger and slower.
- Slippage models are simple (fixed bps, linear in participation); they are assumptions, printed
  in every report, not calibrated to any market.
- No survivorship-bias handling: there is no universe of instruments to be biased about yet.
- No multiple-testing correction (deflated Sharpe etc.); sweeps only report the variant count.
- Pure Python loop; fine for daily or hourly research, slow for years of tick data.
- Docker and the compose stack are written but were not run on the machine that built this.

## What I would do next

- Multi-asset portfolios with a shared cash account and per-instrument price scales.
- Deflated Sharpe ratio and probability of backtest overfitting on sweep results.
- A vectorised fast path for simple signals, cross-checked against the event loop.
- Tick / order-book replay with queue-position-aware limit fills.
- Borrow costs, margin and funding for shorts and futures rolls.

## License

MIT, see [LICENSE](LICENSE).
