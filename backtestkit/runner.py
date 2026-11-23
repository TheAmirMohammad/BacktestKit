"""Run orchestration: single runs with provenance, replay, parameter sweeps, walk-forward."""

from __future__ import annotations

import hashlib
import itertools
import json
import platform
from concurrent.futures import ProcessPoolExecutor
from importlib import metadata
from pathlib import Path
from typing import Any

from .config import RunConfig, StrategySpec, SweepConfig, WalkForwardConfig
from .core import CASH_SCALE, PRICE_SCALE, QTY_SCALE, Bar, Fill, to_cash
from .data import load_bars
from .engine import Engine, EngineResult, check_causality
from .metrics import summarize, trade_stats
from .strategy import make_strategy

PKG_DIR = Path(__file__).parent


def code_version() -> dict[str, str]:
    """Package version plus a hash of the engine source, so a run pins the exact code."""
    h = hashlib.sha256()
    for p in sorted(PKG_DIR.glob("*.py")):
        h.update(p.name.encode() + b"\0" + p.read_bytes())
    try:
        ver = metadata.version("backtestkit")
    except metadata.PackageNotFoundError:
        ver = "unknown"
    return {"package": ver, "source_sha256": h.hexdigest(), "python": platform.python_version()}


def result_hash(fills: list[Fill], equity: list[int]) -> str:
    h = hashlib.sha256()
    for f in fills:
        h.update(f"{f.order_id},{f.index},{f.side},{f.qty},{f.price},{f.fee};".encode())
    h.update(",".join(map(str, equity)).encode())
    return h.hexdigest()


def simulate(
    cfg: RunConfig,
    bars: list[Bar],
    strategy: StrategySpec | None = None,
    warmup: int | None = None,
    check: bool | None = None,
) -> EngineResult:
    spec = strategy or cfg.strategy

    def make(bs: list[Bar]) -> Engine:
        return Engine(
            bs,
            make_strategy(spec.name, spec.params),
            cfg.costs,
            to_cash(cfg.initial_cash),
            cfg.allow_short,
            cfg.warmup if warmup is None else warmup,
            cfg.seed,
        )

    res = make(bars).run()
    if cfg.check_causality if check is None else check:
        res.stats["causality_cuts"] = len(
            check_causality(make, bars, res.decisions, cfg.causality_cuts)
        )
    return res


def _fill_row(f: Fill, bars: list[Bar]) -> dict[str, Any]:
    return {
        "order_id": f.order_id,
        "bar": f.index,
        "ts": f.ts,
        "side": "buy" if f.side > 0 else "sell",
        "qty": f.qty / QTY_SCALE,
        "price": f.price / PRICE_SCALE,
        "ref_price": f.ref_price / PRICE_SCALE,
        "fee": f.fee / CASH_SCALE,
        "slippage": f.slippage_cost / CASH_SCALE,
        "realized": f.realized / CASH_SCALE,
    }


def run_backtest(
    cfg: RunConfig,
    base_dir: Path | None = None,
    max_bars: int | None = None,
    with_curves: bool = True,
) -> dict[str, Any]:
    """One run -> a JSON-serializable record: metrics (net and gross), baseline, provenance."""
    bars, manifest = load_bars(cfg.data, base_dir, max_bars)
    res = simulate(cfg, bars)
    baseline = simulate(cfg, bars, StrategySpec(name="buy_and_hold"), check=False)
    rec: dict[str, Any] = {
        "config": cfg.model_dump(mode="json"),
        "config_sha256": hashlib.sha256(cfg.model_dump_json().encode()).hexdigest(),
        "data": manifest,
        "code": code_version(),
        "seed": cfg.seed,
        "metrics": {
            "net": summarize(res.equity, cfg.bars_per_year),
            "gross": summarize(res.gross_equity, cfg.bars_per_year),
            "trades": trade_stats(res.fills, res.exposure),
            "buy_and_hold_net": summarize(baseline.equity, cfg.bars_per_year),
        },
        "orders": {
            s: sum(o.status == s for o in res.orders)
            for s in ("open", "filled", "cancelled", "expired", "rejected")
        },
        "causality_cuts_checked": res.stats.get("causality_cuts", 0),
        "result_sha256": result_hash(res.fills, res.equity),
        "trades": [_fill_row(f, bars) for f in res.fills],
    }
    if with_curves:
        rec["curves"] = {
            "ts": [b.ts for b in bars],
            "equity": res.equity,
            "gross_equity": res.gross_equity,
            "buy_and_hold": baseline.equity,
        }
    return rec


def replay(record: dict[str, Any], base_dir: Path | None = None) -> tuple[bool, str]:
    """Re-run a recorded run; identical when the data hash and result hash both match."""
    new = run_backtest(RunConfig.model_validate(record["config"]), base_dir, with_curves=False)
    if new["data"]["sha256"] != record["data"]["sha256"]:
        return False, "data changed since the run was recorded"
    if new["code"]["source_sha256"] != record["code"]["source_sha256"]:
        note = " (engine source differs from the recorded version)"
    else:
        note = ""
    ok = new["result_sha256"] == record["result_sha256"]
    return ok, ("identical" if ok else "results differ") + note


# -------------------------------------------------------------------- sweeps
def _set(d: dict[str, Any], dotted: str, value: Any) -> None:
    *path, last = dotted.split(".")
    for k in path:
        d = d.setdefault(k, {})
    d[last] = value


def expand(base: RunConfig, grid: dict[str, list[Any]]) -> list[tuple[dict[str, Any], RunConfig]]:
    """Cartesian product of the grid. Keys are dotted paths, e.g. strategy.params.fast."""
    keys = sorted(grid)
    out = []
    for combo in itertools.product(*(grid[k] for k in keys)):
        d = base.model_dump(mode="json")
        params = dict(zip(keys, combo, strict=True))
        for k, v in params.items():
            _set(d, k, v)
        out.append((params, RunConfig.model_validate(d)))
    return out


def _metric_on(args: tuple[RunConfig, list[Bar], int, str]) -> float:
    cfg, bars, warmup, metric = args
    eq = simulate(cfg, bars, warmup=warmup, check=False).equity
    return summarize(eq, cfg.bars_per_year)[metric]


def _sweep_one(cfg: RunConfig) -> dict[str, Any]:
    rec = run_backtest(cfg, with_curves=False)
    return {k: rec[k] for k in ("metrics", "result_sha256", "config_sha256")}


def sweep(sc: SweepConfig) -> dict[str, Any]:
    variants = expand(sc.base, sc.grid)
    with ProcessPoolExecutor(sc.workers) if sc.workers > 1 else _Serial() as pool:
        results = list(pool.map(_sweep_one, [c for _, c in variants]))
    rows = [{"params": p, **r} for (p, _), r in zip(variants, results, strict=True)]
    rows.sort(key=lambda r: r["metrics"]["net"][sc.metric], reverse=True)
    return {
        "metric": sc.metric,
        "n_variants": len(rows),
        "rows": rows,
        "warning": "best-of-N in-sample; use walk-forward for an honest estimate",
    }


class _Serial:
    def __enter__(self) -> _Serial:
        return self

    def __exit__(self, *a: object) -> None:
        return None

    def map(self, fn: Any, it: Any) -> Any:
        return map(fn, it)


# -------------------------------------------------------------------- walk-forward
def split_folds(n: int, n_folds: int, holdout_frac: float) -> tuple[list[tuple[int, int]], int]:
    """Equal contiguous folds over [0, n - holdout); holdout is [n - holdout, n)."""
    hold_start = n - max(1, int(n * holdout_frac))
    size = hold_start // n_folds
    if size < 2:
        raise ValueError("not enough bars for this many folds")
    return [(k * size, (k + 1) * size) for k in range(n_folds)], hold_start


def walk_forward(wc: WalkForwardConfig) -> dict[str, Any]:
    """Rolling: pick the best params on fold k, test them on fold k+1. The final holdout is
    touched exactly once, with params picked on all pre-holdout data."""
    bars, manifest = load_bars(wc.base.data)
    folds, hold = split_folds(len(bars), wc.n_folds, wc.holdout_frac)
    variants = expand(wc.base, wc.grid)
    w = wc.warmup_bars

    def seg(a: int, b: int) -> tuple[list[Bar], int]:
        lo = max(0, a - w)
        return bars[lo:b], a - lo  # warmup bars feed indicators only, no trading

    def best(a: int, b: int) -> tuple[dict[str, Any], RunConfig, float]:
        s, wu = seg(a, b)
        jobs = [(c, s, wu, wc.metric) for _, c in variants]
        with ProcessPoolExecutor(wc.workers) if wc.workers > 1 else _Serial() as pool:
            scores = list(pool.map(_metric_on, jobs))
        i = max(range(len(scores)), key=lambda j: (scores[j], -j))
        return variants[i][0], variants[i][1], scores[i]

    steps = []
    for (ta, tb), (sa, sb) in itertools.pairwise(folds):
        params, cfg, train_score = best(ta, tb)
        s, wu = seg(sa, sb)
        oos = summarize(simulate(cfg, s, warmup=wu, check=False).equity[wu:], cfg.bars_per_year)
        bh = summarize(
            simulate(cfg, s, StrategySpec(name="buy_and_hold"), warmup=wu, check=False).equity[wu:],
            cfg.bars_per_year,
        )
        steps.append(
            {
                "train_range": [ta, tb],
                "test_range": [sa, sb],
                "params": params,
                "train_score": train_score,
                "test_metrics": oos,
                "test_buy_and_hold": bh,
            }
        )
    params, cfg, _ = best(0, hold)
    s, wu = seg(hold, len(bars))
    holdout = summarize(simulate(cfg, s, warmup=wu, check=False).equity[wu:], cfg.bars_per_year)
    return {
        "data": manifest,
        "code": code_version(),
        "metric": wc.metric,
        "n_variants": len(variants),
        "n_evaluations": len(variants) * (len(folds) - 1 + 1),
        "folds": steps,
        "holdout": {"range": [hold, len(bars)], "params": params, "metrics": holdout},
    }


def dumps(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True)
