"""Event loop. Bars are replayed strictly in time order; each bar is one market event.

Per bar t:
  1. match open orders whose ready_index <= t against bar t (exchange fill rules), book fills,
     call strategy.on_fill;
  2. mark equity at the close of t;
  3. call strategy.on_bar (after warmup) with a context that can only see bars 0..t;
     new orders get ready_index = t + latency.

`check_causality` re-runs the strategy on truncated copies of the data and requires every
decision made before the cut to be identical. A strategy that peeks at future bars by any route
(even reaching into engine internals) makes different decisions once the future is removed, and
the run fails with LookaheadError.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .config import CostSpec
from .core import Bar, Fill, Order
from .exchange import Exchange
from .portfolio import Portfolio
from .strategy import Context, LookaheadError, Strategy

Decision = tuple[Any, ...]


@dataclass
class EngineResult:
    fills: list[Fill]
    equity: list[int]  # net, cash units, one per bar
    gross_equity: list[int]  # same path with fees and slippage added back
    exposure: list[float]
    orders: list[Order]
    decisions: list[Decision]
    portfolio: Portfolio
    stats: dict[str, int] = field(default_factory=dict)


class Engine:
    def __init__(
        self,
        bars: list[Bar],
        strategy: Strategy,
        costs: CostSpec,
        initial_cash: int,
        allow_short: bool = False,
        warmup: int = 0,
        seed: int = 0,
    ) -> None:
        self.bars = bars
        self.strategy = strategy
        self.costs = costs
        self.exchange = Exchange(costs, allow_short)
        self.portfolio = Portfolio(initial_cash)
        self.warmup = warmup
        self.index = -1
        self.open_orders: list[Order] = []
        self.orders: list[Order] = []
        self.decisions: list[Decision] = []
        self.ctx = Context(self, seed)
        self._in_decision = False

    # ---------------------------------------------------------------- called via Context
    def submit(self, side: int, qty: int, limit: int | None) -> int | None:
        if not self._in_decision:
            raise LookaheadError("orders may only be placed from on_bar / on_fill")
        if qty <= 0:
            return None
        if limit is not None and limit <= 0:
            raise ValueError("limit price must be positive")
        t = self.index
        ready = t + self.costs.latency_bars
        o = Order(
            len(self.orders) + 1,
            side,
            qty,
            qty,
            limit,
            t,
            ready,
            ready + self.costs.order_ttl_bars - 1,
        )
        self.orders.append(o)
        self.open_orders.append(o)
        self.decisions.append((t, "submit", o.id, side, qty, limit))
        return o.id

    def cancel(self, order_id: int) -> None:
        # ponytail: cancels take effect immediately (before the next bar); a cancel-latency model
        # would queue them like orders.
        for o in self.open_orders:
            if o.id == order_id:
                o.status = "cancelled"
                self.decisions.append((self.index, "cancel", order_id))
        self.open_orders = [o for o in self.open_orders if o.status == "open"]

    # ---------------------------------------------------------------- loop
    def run(self) -> EngineResult:
        pf, ex = self.portfolio, self.exchange
        fills: list[Fill] = []
        equity: list[int] = []
        gross: list[int] = []
        exposure: list[float] = []
        self._in_decision = True
        self.strategy.initialize(self.ctx)
        self._in_decision = False
        for t, bar in enumerate(self.bars):
            self.index = t
            budget = ex.budget(bar)
            for o in self.open_orders:
                if o.ready_index > t:
                    continue
                if t > o.expires_index:
                    o.status = "expired"
                    continue
                f = ex.try_fill(o, bar, t, pf.cash, pf.qty, budget)
                if f is None:
                    continue
                pf.apply(f)
                fills.append(f)
                o.remaining -= f.qty
                if budget is not None:
                    budget -= f.qty
                if o.remaining == 0:
                    o.status = "filled"
                self._in_decision = True
                self.strategy.on_fill(self.ctx, f)
                self._in_decision = False
            self.open_orders = [o for o in self.open_orders if o.status == "open"]
            equity.append(pf.equity(bar.close))
            gross.append(pf.gross_equity(bar.close))
            exposure.append(pf.exposure(bar.close))
            if t >= self.warmup:
                self._in_decision = True
                self.strategy.on_bar(self.ctx)
                self._in_decision = False
        return EngineResult(
            fills,
            equity,
            gross,
            exposure,
            self.orders,
            self.decisions,
            pf,
            {"bars": len(self.bars), "orders": len(self.orders)},
        )


def check_causality(make: Any, bars: list[Bar], full: list[Decision], cuts: int) -> list[int]:
    """Re-run on bars[:cut] for `cuts` evenly spaced cuts; decisions before each cut must match.

    `make(bars)` builds a fresh Engine. Returns the cut points checked; raises LookaheadError on
    the first divergence. Cost: about cuts/2 extra full runs.
    """
    n = len(bars)
    points = sorted({max(2, n * k // (cuts + 1)) for k in range(1, cuts + 1)} - {n})
    for cut in points:
        try:
            part = make(bars[:cut]).run().decisions
        except IndexError as e:  # peeking past the end of the truncated series
            raise LookaheadError(f"strategy read past bar {cut - 1}: {e}") from e
        want = [d for d in full if d[0] < cut]
        if part != want:
            first = next(
                (i for i, (a, b) in enumerate(zip(part, want, strict=False)) if a != b),
                min(len(part), len(want)),
            )
            got = part[first] if first < len(part) else None
            exp = want[first] if first < len(want) else None
            raise LookaheadError(
                f"decisions differ when data is cut at bar {cut}: with future {exp}, without {got}"
            )
    return points
