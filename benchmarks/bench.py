"""Throughput benchmark on SYNTHETIC data. Usage: python benchmarks/bench.py [n_bars]

Prints bars/second for the bare engine loop and for a full run with the causality check.
"""

from __future__ import annotations

import platform
import sys
import time

from backtestkit.config import CostSpec, RunConfig, SlippageSpec, SynthSpec
from backtestkit.core import to_cash
from backtestkit.data import generate
from backtestkit.engine import Engine
from backtestkit.runner import simulate
from backtestkit.strategy import make_strategy


def best_of(fn, k: int = 3) -> float:  # type: ignore[no-untyped-def]
    times = []
    for _ in range(k):
        t = time.perf_counter()
        fn()
        times.append(time.perf_counter() - t)
    return min(times)


def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 200_000
    bars = generate(SynthSpec(kind="regime", n=n, seed=1))
    costs = CostSpec(fee_bps=5, slippage=SlippageSpec(model="volume_impact", bps=20))
    print(
        f"python {platform.python_version()} on {platform.machine()}, {n} synthetic bars, best of 3"
    )
    for name, params in [
        ("buy_and_hold", {}),
        ("sma_cross", {"fast": 10, "slow": 50}),
        ("zscore_revert", {"lookback": 20}),
    ]:
        s = best_of(
            lambda nm=name, p=params: Engine(bars, make_strategy(nm, p), costs, to_cash(1e6)).run()
        )
        print(f"engine  {name:14s} {n / s:>10,.0f} bars/s  ({s:.2f}s)")
    cfg = RunConfig.model_validate(
        {
            "data": {"synthetic": {"n": 10}},
            "strategy": {"name": "sma_cross"},
            "costs": costs.model_dump(),
        }
    )
    s = best_of(lambda: simulate(cfg, bars, check=True), 1)
    print(f"run+causality(cuts={cfg.causality_cuts}) sma_cross {n / s:>10,.0f} bars/s  ({s:.2f}s)")


if __name__ == "__main__":
    main()
