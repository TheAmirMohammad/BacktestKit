"""Strategy interface, the read-only context a strategy sees, and the built-in strategies.

A strategy only ever receives a `Context`. The context exposes bars up to and including the
current one; asking for anything later raises `LookaheadError`. Orders placed while handling bar t
become matchable at bar t + latency (>= 1), so the decision bar's own prices are never used.
Strategies that reach around the context (globals, private attributes) are caught by the engine's
prefix-causality check instead, see `engine.check_causality`.
"""

from __future__ import annotations

import math
import random
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .core import BUY, PRICE_SCALE, QTY_SCALE, SELL, Bar, Fill, cash_f, to_lots, to_ticks

if TYPE_CHECKING:
    from .engine import Engine


class LookaheadError(RuntimeError):
    """A strategy asked for, or acted on, data from after the current event."""


class Context:
    """What a strategy may see and do on the current bar. Read-only market history."""

    def __init__(self, engine: Engine, seed: int) -> None:
        self._e = engine
        self.rng = random.Random(seed)

    # ---------------------------------------------------------------- market data (past only)
    @property
    def index(self) -> int:
        return self._e.index

    @property
    def bar(self) -> Bar:
        return self._e.bars[self._e.index]

    def history(self, k: int) -> Bar:
        """k bars ago (0 = current). Negative k would be the future and is refused."""
        if k < 0:
            raise LookaheadError(f"bar {k} is in the future")
        if k > self._e.index:
            raise IndexError(f"only {self._e.index + 1} bars of history")
        return self._e.bars[self._e.index - k]

    def closes(self, n: int) -> list[float]:
        """Last n closes up to and including the current bar (fewer at the start)."""
        i = self._e.index
        return [b.close / PRICE_SCALE for b in self._e.bars[max(0, i + 1 - n) : i + 1]]

    # ---------------------------------------------------------------- account
    @property
    def position(self) -> float:
        return self._e.portfolio.qty / QTY_SCALE

    @property
    def cash(self) -> float:
        return cash_f(self._e.portfolio.cash)

    @property
    def equity(self) -> float:
        return cash_f(self._e.portfolio.equity(self.bar.close))

    def open_orders(self) -> list[int]:
        return [o.id for o in self._e.open_orders]

    # ---------------------------------------------------------------- orders
    def buy(self, qty: float, limit: float | None = None) -> int | None:
        return self._e.submit(BUY, to_lots(qty), None if limit is None else to_ticks(limit))

    def sell(self, qty: float, limit: float | None = None) -> int | None:
        return self._e.submit(SELL, to_lots(qty), None if limit is None else to_ticks(limit))

    def cancel(self, order_id: int) -> None:
        self._e.cancel(order_id)

    def cancel_all(self) -> None:
        for oid in self.open_orders():
            self._e.cancel(oid)

    def target_percent(self, frac: float) -> int | None:
        """Cancel open orders and send a market order moving the position to frac * equity.

        Sizing uses the current close; the fill happens later at a different price, so the
        realized weight drifts. Buys that cash cannot cover are shrunk by the exchange.
        """
        self.cancel_all()
        close = self.bar.close / PRICE_SCALE
        target = to_lots(abs(frac) * self.equity / close) * (1 if frac >= 0 else -1)
        diff = target - self._e.portfolio.qty
        if diff == 0:
            return None
        return self._e.submit(BUY if diff > 0 else SELL, abs(diff), None)


class Strategy:
    """Base class. Override any of the three hooks; params arrive as keyword arguments."""

    name = "base"

    def __init__(self, **params: Any) -> None:
        self.params = params

    def initialize(self, ctx: Context) -> None:
        """Called once before the first bar."""

    def on_bar(self, ctx: Context) -> None:
        """Called after the close of every bar past warmup: the 'on event' hook."""

    def on_fill(self, ctx: Context, fill: Fill) -> None:
        """Called for every (partial) fill, before on_bar of the bar it happened on."""


# -------------------------------------------------------------------- built-ins
class BuyAndHold(Strategy):
    """Baseline: go `allocation` long on the first bar, never trade again."""

    name = "buy_and_hold"

    def on_bar(self, ctx: Context) -> None:
        if ctx.position == 0 and not ctx.open_orders() and not getattr(self, "_done", False):
            ctx.target_percent(float(self.params.get("allocation", 0.99)))
            self._done = True


class SmaCross(Strategy):
    """Long when the fast SMA is above the slow SMA, flat otherwise."""

    name = "sma_cross"

    def initialize(self, ctx: Context) -> None:
        self.fast = int(self.params.get("fast", 10))
        self.slow = int(self.params.get("slow", 50))
        self.alloc = float(self.params.get("allocation", 0.99))
        if not 0 < self.fast < self.slow:
            raise ValueError("sma_cross needs 0 < fast < slow")
        self.win: deque[float] = deque(maxlen=self.slow)
        self.long = False

    def on_bar(self, ctx: Context) -> None:
        self.win.append(ctx.bar.close_f)
        if len(self.win) < self.slow:
            return
        fast = sum(list(self.win)[-self.fast :]) / self.fast
        slow = sum(self.win) / self.slow
        if fast > slow and not self.long:
            ctx.target_percent(self.alloc)
            self.long = True
        elif fast < slow and self.long:
            ctx.target_percent(0.0)
            self.long = False


class ZScoreRevert(Strategy):
    """Mean reversion with limit orders: bid below the close when the z-score is low, exit at
    market when it reverts. Exercises the limit-order and expiry paths."""

    name = "zscore_revert"

    def initialize(self, ctx: Context) -> None:
        self.n = int(self.params.get("lookback", 20))
        self.entry = float(self.params.get("entry_z", -1.5))
        self.exit = float(self.params.get("exit_z", 0.0))
        self.offset = float(self.params.get("limit_offset", 0.002))
        self.alloc = float(self.params.get("allocation", 0.5))

    def on_bar(self, ctx: Context) -> None:
        xs = ctx.closes(self.n)
        if len(xs) < self.n:
            return
        mean = sum(xs) / self.n
        sd = math.sqrt(sum((x - mean) ** 2 for x in xs) / self.n)
        if sd == 0:
            return
        z = (xs[-1] - mean) / sd
        if ctx.position == 0 and z < self.entry and not ctx.open_orders():
            px = xs[-1] * (1 - self.offset)
            ctx.buy(self.alloc * ctx.equity / px, limit=px)
        elif ctx.position > 0 and z > self.exit:
            ctx.cancel_all()
            ctx.sell(ctx.position)


class RandomEntry(Strategy):
    """Baseline that flips a seeded coin each bar. Shows what pure noise trading costs."""

    name = "random"

    def on_bar(self, ctx: Context) -> None:
        if ctx.rng.random() < float(self.params.get("p_trade", 0.05)):
            ctx.target_percent(
                0.0 if ctx.position > 0 else float(self.params.get("allocation", 0.99))
            )


REGISTRY: dict[str, Callable[..., Strategy]] = {
    s.name: s for s in (BuyAndHold, SmaCross, ZScoreRevert, RandomEntry)
}


def make_strategy(name: str, params: dict[str, Any]) -> Strategy:
    """Strategies are looked up by name only; the API can never load arbitrary code."""
    try:
        return REGISTRY[name](**params)
    except KeyError:
        raise ValueError(f"unknown strategy {name!r}; known: {sorted(REGISTRY)}") from None
