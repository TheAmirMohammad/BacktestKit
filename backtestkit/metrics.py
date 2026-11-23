"""Performance metrics computed from an equity curve (floats are fine here: reporting only)."""

from __future__ import annotations

import math

from .core import CASH_SCALE, Fill


def drawdown(equity: list[float]) -> list[float]:
    peak = -math.inf
    out = []
    for e in equity:
        peak = max(peak, e)
        out.append(e / peak - 1 if peak > 0 else 0.0)
    return out


def summarize(equity_units: list[int], bars_per_year: int) -> dict[str, float]:
    eq = [e / CASH_SCALE for e in equity_units]
    rets = [b / a - 1 for a, b in zip(eq, eq[1:], strict=False) if a > 0]
    n = len(rets)
    mean = sum(rets) / n if n else 0.0
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (n - 1)) if n > 1 else 0.0
    total = eq[-1] / eq[0] - 1
    years = n / bars_per_year if n else 0.0
    cagr = (eq[-1] / eq[0]) ** (1 / years) - 1 if years > 0 and eq[-1] > 0 else -1.0
    mdd = min(drawdown(eq), default=0.0)
    return {
        "total_return": total,
        "cagr": cagr,
        "volatility": sd * math.sqrt(bars_per_year),
        "sharpe": mean / sd * math.sqrt(bars_per_year) if sd > 0 else 0.0,
        "max_drawdown": mdd,
        "calmar": cagr / -mdd if mdd < 0 else 0.0,
        "final_equity": eq[-1],
    }


def trade_stats(fills: list[Fill], exposure: list[float]) -> dict[str, float]:
    closing = [f.realized for f in fills if f.realized != 0]
    finite = [x for x in exposure if math.isfinite(x)]
    return {
        "n_fills": len(fills),
        "n_closing_fills": len(closing),
        "win_rate": sum(r > 0 for r in closing) / len(closing) if closing else 0.0,
        "fees_paid": sum(f.fee for f in fills) / CASH_SCALE,
        "slippage_paid": sum(f.slippage_cost for f in fills) / CASH_SCALE,
        "turnover_notional": sum(f.price * f.qty for f in fills) / CASH_SCALE,
        "avg_exposure": sum(finite) / len(finite) if finite else 0.0,
    }
