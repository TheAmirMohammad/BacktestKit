"""Engine, no-lookahead guarantees, execution model and reproducibility."""

from __future__ import annotations

import pytest

from backtestkit.config import CostSpec, RunConfig, SlippageSpec, SynthSpec
from backtestkit.core import BUY, PRICE_SCALE, Bar, to_cash
from backtestkit.data import generate
from backtestkit.engine import Engine, check_causality
from backtestkit.runner import replay, run_backtest, simulate
from backtestkit.strategy import REGISTRY, Context, LookaheadError, Strategy

FREE = CostSpec(fee_bps=0, slippage=SlippageSpec(model="none"))


def bar(ts: int, o: float, h: float, lo: float, c: float, v: float | None = None) -> Bar:
    s = PRICE_SCALE
    return Bar(
        ts,
        round(o * s),
        round(h * s),
        round(lo * s),
        round(c * s),
        None if v is None else round(v * 10_000),
    )


def engine(
    bars: list[Bar], strat: Strategy, costs: CostSpec = FREE, cash: float = 10_000
) -> Engine:
    return Engine(bars, strat, costs, to_cash(cash))


class Script(Strategy):
    """Places the scripted orders on the given bar indices."""

    def __init__(self, plan: dict[int, list[tuple[str, float, float | None]]]) -> None:
        super().__init__()
        self.plan = plan
        self.fills: list[int] = []

    def on_bar(self, ctx: Context) -> None:
        for side, qty, limit in self.plan.get(ctx.index, []):
            (ctx.buy if side == "buy" else ctx.sell)(qty, limit)

    def on_fill(self, ctx: Context, fill) -> None:  # type: ignore[no-untyped-def]
        self.fills.append(fill.index)


# ------------------------------------------------------------------ cheating strategies
class PeekViaContext(Strategy):
    def on_bar(self, ctx: Context) -> None:
        ctx.history(-1)


class PeekViaInternals(Strategy):
    """Reaches around the context into the engine's bar list: buys before every up-move."""

    def on_bar(self, ctx: Context) -> None:
        bars = ctx._e.bars
        i = ctx.index
        if i + 1 < len(bars) and bars[i + 1].close > bars[i].close and ctx.position == 0:
            ctx.buy(1)
        elif ctx.position > 0:
            ctx.sell(ctx.position)


class PeekViaClosure(Strategy):
    """Was handed the full series at construction time, like a precomputed signal column."""

    def __init__(self, future: list[Bar]) -> None:
        super().__init__()
        self.future = future

    def on_bar(self, ctx: Context) -> None:
        nxt = self.future[ctx.index + 1] if ctx.index + 1 < len(self.future) else None
        if nxt is not None and nxt.close > ctx.bar.close:
            ctx.buy(0.5)


SYN = generate(SynthSpec(kind="random_walk", n=300, seed=3))


def test_context_refuses_future_bar() -> None:
    with pytest.raises(LookaheadError):
        engine(SYN, PeekViaContext()).run()


def test_causality_check_catches_strategy_reading_engine_internals() -> None:
    full = engine(SYN, PeekViaInternals()).run()
    assert full.fills, "the cheat must actually trade for the test to mean anything"
    with pytest.raises(LookaheadError, match="cut at bar"):
        check_causality(lambda b: engine(b, PeekViaInternals()), SYN, full.decisions, 5)


def test_causality_check_catches_precomputed_future_signal() -> None:
    full = engine(SYN, PeekViaClosure(SYN)).run()
    with pytest.raises(LookaheadError):
        # the strategy is rebuilt from the truncated data (as the runner does), so at the cut
        # its "next bar" is gone and the decision differs from the full run
        check_causality(lambda b: engine(b, PeekViaClosure(b)), SYN, full.decisions, 5)


@pytest.mark.parametrize("name", sorted(REGISTRY))
def test_builtin_strategies_pass_causality_check(name: str) -> None:
    cfg = RunConfig.model_validate(
        {
            "data": {"synthetic": {"kind": "regime", "n": 600, "seed": 1}},
            "strategy": {"name": name},
            "causality_cuts": 8,
        }
    )
    rec = run_backtest(cfg, with_curves=False)
    assert rec["causality_cuts_checked"] == 8


def test_orders_outside_hooks_are_refused() -> None:
    e = engine(SYN, Strategy())
    with pytest.raises(LookaheadError):
        e.submit(BUY, 1, None)


# ------------------------------------------------------------------ execution model
BARS = [
    bar(0, 100, 101, 99, 100, 10),
    bar(1, 102, 104, 101, 103, 10),
    bar(2, 103, 105, 95, 96, 10),
    bar(3, 96, 97, 90, 92, 10),
    bar(4, 92, 93, 91, 92, 10),
]


def test_market_order_fills_at_next_bar_open_never_decision_bar() -> None:
    s = Script({0: [("buy", 1, None)]})
    res = engine(BARS, s).run()
    (f,) = res.fills
    assert f.index == 1 and f.price == 102 * PRICE_SCALE


def test_latency_delays_fill() -> None:
    s = Script({0: [("buy", 1, None)]})
    res = engine(
        BARS, s, CostSpec(fee_bps=0, slippage=SlippageSpec(model="none"), latency_bars=3)
    ).run()
    assert res.fills[0].index == 3 and res.fills[0].price == 96 * PRICE_SCALE


def test_limit_buy_needs_trade_through_and_gets_limit_price() -> None:
    # bar 2 low is 95: a 95 limit only touches (no fill in trade_through), 96 trades through.
    touch = engine(BARS, Script({1: [("buy", 1, 95.0)]})).run()
    assert [(f.index, f.price) for f in touch.fills] == [(3, 95 * PRICE_SCALE)]  # bar 3 low 90
    through = engine(BARS, Script({1: [("buy", 1, 96.0)]})).run()
    (f,) = through.fills
    assert f.index == 2 and f.price == 96 * PRICE_SCALE


def test_limit_buy_gapping_through_fills_at_open() -> None:
    res = engine(BARS, Script({2: [("buy", 1, 97.5)]})).run()
    (f,) = res.fills
    assert f.index == 3 and f.price == 96 * PRICE_SCALE  # opened below the limit: better price


def test_limit_order_expires_after_ttl() -> None:
    costs = CostSpec(fee_bps=0, slippage=SlippageSpec(model="none"), order_ttl_bars=1)
    res = engine(BARS, Script({0: [("buy", 1, 50.0)]}), costs).run()
    assert not res.fills and res.orders[0].status == "expired"


def test_partial_fills_respect_participation() -> None:
    costs = CostSpec(
        fee_bps=0, slippage=SlippageSpec(model="none"), participation=0.1, order_ttl_bars=10
    )
    res = engine(BARS, Script({0: [("buy", 2.5, None)]}), costs).run()
    assert [f.qty for f in res.fills] == [10_000, 10_000, 5_000]  # 1.0 lot/bar of 10 volume
    assert res.orders[0].status == "filled"


def test_fees_and_slippage_go_against_the_trader() -> None:
    costs = CostSpec(fee_bps=10, slippage=SlippageSpec(model="fixed_bps", bps=50))
    res = engine(BARS, Script({0: [("buy", 1, None)], 1: [("sell", 1, None)]}), costs).run()
    buy, sell = res.fills
    assert buy.price > buy.ref_price and sell.price < sell.ref_price
    assert buy.fee > 0 and sell.fee > 0
    assert (
        res.equity[-1]
        < engine(BARS, Script({0: [("buy", 1, None)], 1: [("sell", 1, None)]})).run().equity[-1]
    )


def test_buy_is_shrunk_to_cash_and_short_refused() -> None:
    res = engine(
        BARS, Script({0: [("buy", 1000, None)], 2: [("sell", 5000, None)]}), cash=1_000
    ).run()
    buy = res.fills[0]
    assert buy.qty * buy.price + buy.fee <= to_cash(1_000)
    assert res.portfolio.qty >= 0


# ------------------------------------------------------------------ reproducibility
CFG = RunConfig.model_validate(
    {
        "data": {"synthetic": {"kind": "regime", "n": 800, "seed": 11}},
        "strategy": {"name": "zscore_revert", "params": {"lookback": 15}},
        "costs": {
            "fee_bps": 3,
            "slippage": {"model": "volume_impact", "bps": 20},
            "participation": 0.05,
        },
    }
)


def test_same_config_same_result_hash() -> None:
    a = run_backtest(CFG, with_curves=False)
    b = run_backtest(CFG, with_curves=False)
    assert a["result_sha256"] == b["result_sha256"] and a["data"]["sha256"] == b["data"]["sha256"]


def test_replay_reproduces_recorded_run_and_detects_tampering() -> None:
    rec = run_backtest(CFG, with_curves=False)
    assert replay(rec) == (True, "identical")
    rec["result_sha256"] = "0" * 64
    assert replay(rec)[0] is False


def test_random_strategy_is_seeded() -> None:
    cfg = CFG.model_copy(update={"strategy": CFG.strategy.model_copy(update={"name": "random"})})
    a = simulate(cfg, generate(SynthSpec(n=400, seed=2)), check=False)
    b = simulate(cfg, generate(SynthSpec(n=400, seed=2)), check=False)
    other = simulate(
        cfg.model_copy(update={"seed": 9}), generate(SynthSpec(n=400, seed=2)), check=False
    )
    assert a.decisions == b.decisions != other.decisions
