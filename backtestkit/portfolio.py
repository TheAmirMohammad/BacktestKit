"""Integer portfolio accounting with average-cost realized P&L and a cost ledger.

Invariant (checked by tests, exact in integers):
    equity == initial_cash + realized - fees + (qty * mark - basis)
where `basis` is the signed cost of the open position. `gross_equity` adds back the fees and
slippage paid so far, i.e. the same path "before costs".
"""

from __future__ import annotations

from .core import Fill


class Portfolio:
    def __init__(self, initial_cash: int) -> None:
        self.initial = initial_cash
        self.cash = initial_cash
        self.qty = 0  # signed lots
        self.basis = 0  # signed cash cost of open position (long > 0, short < 0)
        self.realized = 0
        self.fees = 0
        self.slippage = 0

    def apply(self, f: Fill) -> int:
        """Book a fill; returns realized gross P&L from it."""
        s, q, p = f.side, f.qty, f.price
        realized = 0
        remaining = q
        if self.qty != 0 and (self.qty > 0) != (s > 0):  # reduces / flips
            close = min(q, abs(self.qty))
            removed = abs(self.basis) * close // abs(self.qty)
            removed = removed if self.basis > 0 else -removed
            realized = -s * p * close - removed
            self.basis -= removed
            self.qty += s * close
            remaining = q - close
        if remaining:
            self.basis += s * p * remaining
            self.qty += s * remaining
        self.cash += -s * p * q - f.fee
        self.realized += realized
        self.fees += f.fee
        self.slippage += f.slippage_cost
        f.realized = realized
        return realized

    def equity(self, mark: int) -> int:
        return self.cash + self.qty * mark

    def gross_equity(self, mark: int) -> int:
        return self.equity(mark) + self.fees + self.slippage

    def unrealized(self, mark: int) -> int:
        return self.qty * mark - self.basis

    def exposure(self, mark: int) -> float:
        e = self.equity(mark)
        return abs(self.qty * mark) / e if e > 0 else float("inf")
