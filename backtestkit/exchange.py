"""Simulated exchange: fill rules, fees, slippage, partial fills. Pure integer arithmetic.

Fill model (every rule is an assumption listed in the report):
* An order decided on bar t (after its close) becomes matchable on bar t+latency, latency >= 1.
  It can never fill at a price from the bar it was decided on.
* Market order: fills at the OPEN of the matching bar, then slippage moves it against the trader.
* Limit order: fills only if the bar trades THROUGH the limit (strictly beyond it; "touch" mode
  relaxes to equal). If the bar opens already through the limit it fills at the open (price
  improvement), otherwise at the limit. No slippage on limit fills.
* Partial fills: if volume is known and `participation` is set, all orders together may take at
  most participation * bar volume per bar; the rest stays open until ttl.
* Close-only data (open=high=low=close) is supported; limit orders then rarely fill.
* Buys are shrunk to what cash affords (fee included); sells are capped at the position unless
  shorting is allowed. A fully blocked order is rejected.
"""

from __future__ import annotations

from .config import CostSpec
from .core import BUY, Bar, Fill, Order, ceil_div, to_cash

PPM = 1_000_000


class Exchange:
    def __init__(self, spec: CostSpec, allow_short: bool = False) -> None:
        self.spec = spec
        self.allow_short = allow_short
        self.fee_ppm = round(spec.fee_bps * 100)
        self.min_fee = to_cash(spec.min_fee)
        self.slip_ppm = round(spec.slippage.bps * 100)
        self.model = spec.slippage.model
        self.strict = spec.limit_fill == "trade_through"

    def budget(self, bar: Bar) -> int | None:
        """Lots that may be filled on this bar across all orders; None = unlimited."""
        if self.spec.participation is None or bar.volume is None:
            return None
        return int(bar.volume * self.spec.participation)

    def fee(self, notional: int) -> int:
        return max(ceil_div(notional * self.fee_ppm, PPM), self.min_fee) if notional else 0

    def _slipped(self, side: int, ref: int, qty: int, bar: Bar) -> int:
        if self.model == "none" or self.slip_ppm == 0:
            return ref
        ppm = self.slip_ppm
        if self.model == "volume_impact":
            if bar.volume is None or bar.volume == 0:
                raise ValueError("volume_impact slippage needs volume on every bar")
            ppm = ceil_div(self.slip_ppm * qty, bar.volume)
        # rounding always against the trader: buys round up, sells round down
        return ceil_div(ref * (PPM + ppm), PPM) if side == BUY else max(1, ref * (PPM - ppm) // PPM)

    def try_fill(
        self, o: Order, bar: Bar, index: int, cash: int, pos: int, budget: int | None
    ) -> Fill | None:
        """Return a fill for order `o` on `bar`, or None. May set o.status = 'rejected'."""
        if o.limit is None:
            ref = bar.open
        elif o.side == BUY:
            if not (bar.low < o.limit if self.strict else bar.low <= o.limit):
                return None
            ref = min(bar.open, o.limit)
        else:
            if not (bar.high > o.limit if self.strict else bar.high >= o.limit):
                return None
            ref = max(bar.open, o.limit)
        qty = o.remaining
        if budget is not None:
            qty = min(qty, budget)
            if qty <= 0:
                return None  # volume exhausted this bar, stays open
        if o.side != BUY and not self.allow_short:
            qty = min(qty, max(pos, 0))
        price = ref if o.limit is not None else self._slipped(o.side, ref, qty, bar)
        if o.side == BUY:
            affordable = self._affordable(qty, price, cash)
            if 0 < affordable < qty and o.limit is None:
                price = self._slipped(o.side, ref, affordable, bar)  # impact is monotone in size
            qty = affordable
        if qty <= 0:
            o.status = "rejected"
            return None
        notional = price * qty
        return Fill(
            o.id, index, bar.ts, o.side, qty, price, ref, self.fee(notional), abs(price - ref) * qty
        )

    def _affordable(self, qty: int, price: int, cash: int) -> int:
        if cash <= 0:
            return 0
        q = min(qty, cash * PPM // (price * (PPM + self.fee_ppm)))
        if q > 0 and price * q + self.fee(price * q) > cash:
            q = min(q, (cash - self.min_fee) // price)
        while q > 0 and price * q + self.fee(price * q) > cash:
            q -= 1
        return max(q, 0)
