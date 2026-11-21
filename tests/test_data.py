"""Data layer: quality checks, cleaning, parquet round trip, synthetic determinism."""

from __future__ import annotations

from pathlib import Path

import pytest

from backtestkit.config import DataSpec, SynthSpec
from backtestkit.core import Bar
from backtestkit.data import (
    DataError,
    check_bars,
    clean_bars,
    data_sha256,
    generate,
    load_bars,
    read_fred_csv,
    read_parquet,
    write_parquet,
)

DAY = 86_400


def b(ts: int, c: int, lo: int | None = None) -> Bar:
    return Bar(ts, c, c + 10, c - 10 if lo is None else lo, c, 100)


def test_quality_checker_flags_each_problem() -> None:
    bars = [
        b(0, 1000),
        b(DAY, 1000),
        b(DAY, 1010),
        b(0, 1000),
        b(30 * DAY, 2000),
        b(31 * DAY, -5),
        b(32 * DAY, 1000, lo=1500),
    ]
    kinds = check_bars(bars).counts()
    assert kinds["duplicate_ts"] == 1
    assert kinds["non_monotonic"] == 1
    assert kinds["gap"] == 1
    assert kinds["jump"] >= 1
    assert kinds["bad_price"] == 1
    assert kinds["ohlc_inconsistent"] == 1


def test_cleaning_sorts_dedupes_drops_and_never_invents_prices() -> None:
    bars = [b(2 * DAY, 1020), b(0, 1000), b(DAY, 1010), b(DAY, 9999), b(3 * DAY, 0)]
    out, drops = clean_bars(bars)
    assert [x.ts for x in out] == [0, DAY, 2 * DAY]
    assert drops["duplicate_ts"] == 1 and drops["bad_price"] == 1
    assert {x.close for x in out} <= {x.close for x in bars}
    assert not check_bars(out).errors


def test_synthetic_is_deterministic_and_valid() -> None:
    for kind in ("random_walk", "trend", "regime", "mean_revert"):
        a = generate(SynthSpec(kind=kind, n=500, seed=5))
        assert data_sha256(a) == data_sha256(generate(SynthSpec(kind=kind, n=500, seed=5)))
        assert data_sha256(a) != data_sha256(generate(SynthSpec(kind=kind, n=500, seed=6)))
        assert not check_bars(a).errors


def test_parquet_round_trip(tmp_path: Path) -> None:
    bars = generate(SynthSpec(n=300, seed=1))
    write_parquet(tmp_path / "x.parquet", bars)
    assert read_parquet(tmp_path / "x.parquet") == bars


def test_fred_csv_loader_skips_missing_values(tmp_path: Path) -> None:
    p = tmp_path / "f.csv"
    p.write_text("observation_date,DCOILWTICO\n2020-01-02,61.18\n2020-01-03,\n2020-01-06,63.27\n")
    bars, stats = read_fred_csv(p)
    assert len(bars) == 2 and bars[1].close == 632_700
    assert sum(stats.values()) >= 1


def test_load_bars_date_filter_and_manifest(tmp_path: Path) -> None:
    write_parquet(tmp_path / "s.parquet", generate(SynthSpec(n=100, seed=1)))
    bars, man = load_bars(
        DataSpec(path="s.parquet", start="2020-01-10", end="2020-01-19"), base_dir=tmp_path
    )
    assert len(bars) == 10 and man["n_bars"] == 10 and len(man["sha256"]) == 64


def test_bar_limit_and_missing_file(tmp_path: Path) -> None:
    with pytest.raises(DataError):
        load_bars(DataSpec(synthetic=SynthSpec(n=100)), max_bars=50)
    with pytest.raises(DataError):
        load_bars(DataSpec(path="nope.parquet"), base_dir=tmp_path)


def test_bundled_real_data_loads(tmp_path: Path) -> None:
    raw = Path(__file__).parents[1] / "data" / "raw" / "DCOILWTICO.csv"
    bars, man = load_bars(DataSpec(path=str(raw), format="fred_csv"))
    assert man["n_bars"] > 9_000
    # WTI settled at -37.63 on 2020-04-20; the cleaner must drop it rather than trade on it
    assert all(x.close > 0 for x in bars) and man["cleaning"].get("bad_price", 0) >= 1
