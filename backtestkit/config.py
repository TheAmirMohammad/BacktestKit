"""Pydantic config models shared by the CLI (YAML) and the HTTP API (JSON)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SynthSpec(_Strict):
    kind: Literal["random_walk", "trend", "regime", "mean_revert"] = "random_walk"
    n: int = Field(1000, ge=10, le=2_000_000)
    seed: int = 0
    start_price: float = Field(100.0, gt=0)
    dt_seconds: int = Field(86_400, gt=0)
    start_ts: int = 1_577_836_800  # 2020-01-01 UTC


class DataSpec(_Strict):
    path: str | None = None
    format: Literal["parquet", "csv", "fred_csv"] = "parquet"
    synthetic: SynthSpec | None = None
    start: str | None = None  # ISO date, inclusive
    end: str | None = None  # ISO date, inclusive
    clean: bool = True

    @model_validator(mode="after")
    def _one_source(self) -> DataSpec:
        if (self.path is None) == (self.synthetic is None):
            raise ValueError("set exactly one of data.path or data.synthetic")
        return self


class SlippageSpec(_Strict):
    model: Literal["none", "fixed_bps", "volume_impact"] = "fixed_bps"
    bps: float = Field(
        2.0, ge=0, le=10_000
    )  # fixed_bps: per fill; volume_impact: at 100% of bar volume


class CostSpec(_Strict):
    fee_bps: float = Field(5.0, ge=0, le=10_000)
    min_fee: float = Field(0.0, ge=0)
    slippage: SlippageSpec = SlippageSpec()
    latency_bars: int = Field(
        1, ge=1, le=1000
    )  # decision at close of bar t, earliest fill on t+latency
    participation: float | None = Field(None, gt=0, le=1)  # max share of bar volume filled per bar
    limit_fill: Literal["trade_through", "touch"] = "trade_through"
    order_ttl_bars: int = Field(10, ge=1, le=100_000)


class StrategySpec(_Strict):
    name: str
    params: dict[str, Any] = {}


class RunConfig(_Strict):
    data: DataSpec
    strategy: StrategySpec
    costs: CostSpec = CostSpec()
    initial_cash: float = Field(100_000.0, gt=0, le=1e9)
    allow_short: bool = False
    seed: int = 0
    warmup: int = Field(0, ge=0)
    bars_per_year: int = Field(252, ge=1)
    check_causality: bool = True
    causality_cuts: int = Field(5, ge=1, le=50)


class SweepConfig(_Strict):
    base: RunConfig
    grid: dict[str, list[Any]]
    metric: Literal["sharpe", "total_return", "calmar"] = "sharpe"
    workers: int = Field(1, ge=1, le=64)

    @model_validator(mode="after")
    def _grid(self) -> SweepConfig:
        if not self.grid or any(not v for v in self.grid.values()):
            raise ValueError("grid needs at least one parameter with at least one value")
        return self


class WalkForwardConfig(SweepConfig):
    n_folds: int = Field(4, ge=2, le=50)
    holdout_frac: float = Field(0.2, gt=0, lt=0.9)
    warmup_bars: int = Field(100, ge=0)
