"""Core value types and integer money helpers.

All money is integer. A price is stored in ticks (PRICE_SCALE per currency unit), a quantity in
lots (QTY_SCALE per asset unit), so notional = price_ticks * qty_lots is an exact integer in
CASH_SCALE units. No float ever touches cash, positions or realized P&L.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

PRICE_SCALE = 10_000
QTY_SCALE = 10_000
CASH_SCALE = PRICE_SCALE * QTY_SCALE
BUY = 1
SELL = -1


def to_ticks(price: float) -> int:
    return round(price * PRICE_SCALE)


def to_lots(qty: float) -> int:
    """Floor to whole lots; the epsilon absorbs float noise such as 0.3 * 10000 = 2999.99999."""
    return math.floor(qty * QTY_SCALE + 1e-6)


def to_cash(amount: float) -> int:
    return round(amount * CASH_SCALE)


def cash_f(units: int) -> float:
    return units / CASH_SCALE


def ceil_div(a: int, b: int) -> int:
    return -((-a) // b)


@dataclass(frozen=True, slots=True)
class Bar:
    """One candle. ts = UTC epoch seconds. Volume is in lots, or None when the source has none."""

    ts: int
    open: int
    high: int
    low: int
    close: int
    volume: int | None = None

    @property
    def close_f(self) -> float:
        return self.close / PRICE_SCALE


@dataclass(slots=True)
class Order:
    id: int
    side: int
    qty: int
    remaining: int
    limit: int | None
    submit_index: int
    ready_index: int  # first bar index on which the order may be matched
    expires_index: int  # last bar index on which the order may be matched
    status: str = "open"  # open | filled | cancelled | expired | rejected


@dataclass(slots=True)
class Fill:
    order_id: int
    index: int
    ts: int
    side: int
    qty: int
    price: int  # executed price in ticks, after slippage
    ref_price: int  # price before slippage (the observed bar price used)
    fee: int  # cash units
    slippage_cost: int  # cash units, always >= 0 against the trader
    realized: int = 0  # realized gross P&L booked by this fill, cash units
