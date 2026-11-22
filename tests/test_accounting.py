"""Portfolio accounting invariants, checked on random fill sequences (hypothesis)."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from backtestkit.config import CostSpec, SlippageSpec, SynthSpec
from backtestkit.core import BUY, SELL, Fill, to_cash
from backtestkit.data import generate
from backtestkit.engine import Engine
from backtestkit.portfolio import Portfolio
from backtestkit.strategy import RandomEntry

fills = st.lists(
    st.tuples(
        st.sampled_from([BUY, SELL]),
        st.integers(1, 50_000),
        st.integers(1, 5_000_000),
        st.integers(0, 10_000_000),
        st.integers(0, 10_000_000),
    ),
    min_size=1,
    max_size=40,
)


def book(seq: list[tuple[int, int, int, int, int]]) -> tuple[Portfolio, list[Fill]]:
    pf = Portfolio(to_cash(1_000_000))
    out = []
    for i, (side, qty, price, fee, slip) in enumerate(seq):
        f = Fill(i, i, i, side, qty, price, price, fee, slip)
        pf.apply(f)
        out.append(f)
    return pf, out


@settings(max_examples=300, deadline=None)
@given(fills, st.integers(1, 5_000_000))
def test_equity_identity(seq: list[tuple[int, int, int, int, int]], mark: int) -> None:
    """equity - initial == realized + unrealized - fees, exactly, for any fill sequence."""
    pf, _ = book(seq)
    assert pf.equity(mark) - pf.initial == pf.realized + pf.unrealized(mark) - pf.fees


@settings(max_examples=300, deadline=None)
@given(fills)
def test_position_and_cash_conservation(seq: list[tuple[int, int, int, int, int]]) -> None:
    pf, fs = book(seq)
    assert pf.qty == sum(f.side * f.qty for f in fs)
    assert pf.cash == pf.initial - sum(f.side * f.qty * f.price + f.fee for f in fs)
    assert pf.realized == sum(f.realized for f in fs)


@settings(max_examples=200, deadline=None)
@given(fills, st.integers(1, 5_000_000))
def test_flattening_realizes_everything(seq: list[tuple[int, int, int, int, int]], px: int) -> None:
    pf, _ = book(seq)
    if pf.qty:
        pf.apply(Fill(999, 999, 999, SELL if pf.qty > 0 else BUY, abs(pf.qty), px, px, 0, 0))
    assert pf.qty == 0 and pf.basis == 0 and pf.unrealized(px) == 0
    assert pf.cash - pf.initial == pf.realized - pf.fees


@settings(max_examples=200, deadline=None)
@given(fills)
def test_gross_minus_net_is_total_costs(seq: list[tuple[int, int, int, int, int]]) -> None:
    pf, fs = book(seq)
    assert pf.gross_equity(100) - pf.equity(100) == sum(f.fee + f.slippage_cost for f in fs)


def test_integer_money_has_no_drift_over_many_round_trips() -> None:
    """0.1 + 0.2 style drift cannot happen: 100k round trips at a price that is not exact in
    binary floating point leave cash at exactly initial - fees."""
    pf = Portfolio(to_cash(1_000))
    for i in range(100_000):
        pf.apply(Fill(i, i, i, BUY, 3_000, 1_001, 1_001, 1, 0))  # 0.3 units at 0.1001
        pf.apply(Fill(i, i, i, SELL, 3_000, 1_001, 1_001, 1, 0))
    assert pf.cash == to_cash(1_000) - 200_000 and pf.realized == 0


@settings(max_examples=25, deadline=None)
@given(st.integers(0, 10_000), st.floats(0.01, 0.5))
def test_engine_invariants_on_random_trading(seed: int, p: float) -> None:
    """End-to-end: with no shorting, cash and position never go negative, and the final equity
    identity holds against the engine's own fills."""
    bars = generate(SynthSpec(kind="regime", n=200, seed=seed))
    costs = CostSpec(
        fee_bps=7, slippage=SlippageSpec(model="volume_impact", bps=30), participation=0.2
    )
    res = Engine(bars, RandomEntry(p_trade=p), costs, to_cash(10_000), seed=seed).run()
    pf = res.portfolio
    assert pf.cash >= 0 and pf.qty >= 0
    last = bars[-1].close
    assert res.equity[-1] == pf.equity(last)
    assert pf.equity(last) - pf.initial == pf.realized + pf.unrealized(last) - pf.fees
    assert res.gross_equity[-1] - res.equity[-1] == sum(f.fee + f.slippage_cost for f in res.fills)
