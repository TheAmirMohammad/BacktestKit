"""Data layer: Parquet and CSV loaders, quality checker, cleaner, synthetic generator, hashing."""

from __future__ import annotations

import csv
import hashlib
import math
import random
import statistics
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from .config import DataSpec, SynthSpec
from .core import PRICE_SCALE, QTY_SCALE, Bar, to_ticks


class DataError(ValueError):
    pass


# ---------------------------------------------------------------- hashing / parquet io
def data_sha256(bars: list[Bar]) -> str:
    """Content hash over the cleaned bars (not file bytes), so it is stable across writers."""
    h = hashlib.sha256()
    for b in bars:
        h.update(f"{b.ts},{b.open},{b.high},{b.low},{b.close},{b.volume};".encode())
    return h.hexdigest()


def write_parquet(path: str | Path, bars: list[Bar]) -> None:
    tbl = pa.table(
        {
            "ts": pa.array([b.ts for b in bars], pa.int64()),
            "open": pa.array([b.open for b in bars], pa.int64()),
            "high": pa.array([b.high for b in bars], pa.int64()),
            "low": pa.array([b.low for b in bars], pa.int64()),
            "close": pa.array([b.close for b in bars], pa.int64()),
            "volume": pa.array([b.volume for b in bars], pa.int64()),
        }
    ).replace_schema_metadata(
        {
            "price_scale": str(PRICE_SCALE),
            "qty_scale": str(QTY_SCALE),
            "ts_unit": "epoch_seconds_utc",
        }
    )
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(tbl, path)


def read_parquet(path: str | Path) -> list[Bar]:
    tbl = pq.read_table(path)
    meta = tbl.schema.metadata or {}
    if meta.get(b"price_scale", str(PRICE_SCALE).encode()) != str(PRICE_SCALE).encode():
        raise DataError("parquet price_scale differs from engine PRICE_SCALE")
    cols = {n: tbl.column(n).to_pylist() for n in ("ts", "open", "high", "low", "close", "volume")}
    return [Bar(*r) for r in zip(*cols.values(), strict=True)]


# ---------------------------------------------------------------- csv loaders
def _day_ts(s: str) -> int:
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return int(d.timestamp())


def read_fred_csv(path: str | Path) -> tuple[list[Bar], dict[str, int]]:
    """FRED single-series CSV (observation_date,<ID>) -> close-only bars (open=high=low=close).

    Blank or '.' values are missing observations and are dropped, counted in the returned stats.
    Non-positive prices (WTI printed -36.98 on 2020-04-20) are NOT dropped here; the quality
    checker flags them and `clean_bars` removes them, so the manifest records it.
    """
    bars: list[Bar] = []
    stats = {"rows": 0, "missing": 0}
    with open(path, newline="") as f:
        rd = csv.reader(f)
        next(rd)
        for row in rd:
            stats["rows"] += 1
            if len(row) < 2 or row[1].strip() in ("", "."):
                stats["missing"] += 1
                continue
            p = to_ticks(float(row[1]))
            bars.append(Bar(_day_ts(row[0]), p, p, p, p, None))
    return bars, stats


def read_ohlcv_csv(path: str | Path) -> tuple[list[Bar], dict[str, int]]:
    """CSV with header: timestamp,open,high,low,close[,volume]. Prices decimal, volume in units."""
    bars: list[Bar] = []
    stats = {"rows": 0, "missing": 0}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            stats["rows"] += 1
            try:
                ts = int(r["timestamp"]) if r["timestamp"].isdigit() else _day_ts(r["timestamp"])
                vol = r.get("volume")
                bars.append(
                    Bar(
                        ts,
                        to_ticks(float(r["open"])),
                        to_ticks(float(r["high"])),
                        to_ticks(float(r["low"])),
                        to_ticks(float(r["close"])),
                        round(float(vol) * QTY_SCALE) if vol not in (None, "") else None,
                    )
                )
            except (KeyError, ValueError):
                stats["missing"] += 1
    return bars, stats


# ---------------------------------------------------------------- quality
@dataclass(frozen=True, slots=True)
class Issue:
    kind: str  # non_monotonic duplicate_ts bad_price ohlc_inconsistent bad_volume gap jump
    severity: str  # error | warning
    index: int
    detail: str


@dataclass
class QualityReport:
    n_bars: int
    issues: list[Issue] = field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for i in self.issues:
            out[i.kind] = out.get(i.kind, 0) + 1
        return out


def check_bars(bars: list[Bar], gap_factor: float = 5.0, max_jump: float = 0.5) -> QualityReport:
    """Report gaps, duplicate/unordered timestamps, bad prices, inconsistent OHLC and jumps.

    A gap is a step larger than gap_factor times the median step (weekends in daily data are 3x
    and do not trip the default). A jump is a close-to-close move above max_jump (50%).
    """
    rep = QualityReport(len(bars))
    add = rep.issues.append
    steps = [b.ts - a.ts for a, b in zip(bars, bars[1:], strict=False) if b.ts > a.ts]
    med = statistics.median(steps) if steps else 0
    for i, b in enumerate(bars):
        if min(b.open, b.high, b.low, b.close) <= 0:
            add(Issue("bad_price", "error", i, f"non-positive price at ts={b.ts}"))
        elif not (b.low <= min(b.open, b.close) and b.high >= max(b.open, b.close)):
            add(
                Issue(
                    "ohlc_inconsistent", "error", i, f"high/low do not bound open/close ts={b.ts}"
                )
            )
        if b.volume is not None and b.volume < 0:
            add(Issue("bad_volume", "error", i, f"negative volume ts={b.ts}"))
        if i == 0:
            continue
        a = bars[i - 1]
        if b.ts == a.ts:
            add(Issue("duplicate_ts", "error", i, f"duplicate timestamp {b.ts}"))
        elif b.ts < a.ts:
            add(Issue("non_monotonic", "error", i, f"ts goes backwards {a.ts} -> {b.ts}"))
        elif med and b.ts - a.ts > gap_factor * med:
            add(Issue("gap", "warning", i, f"gap of {b.ts - a.ts}s (median step {med}s)"))
        if a.close > 0 and b.close > 0 and abs(b.close / a.close - 1) > max_jump:
            add(Issue("jump", "warning", i, f"close moved {b.close / a.close - 1:+.1%}"))
    return rep


def clean_bars(bars: list[Bar]) -> tuple[list[Bar], dict[str, int]]:
    """Deterministic cleaning: sort by ts, keep first of duplicate timestamps, drop bad rows.

    Gaps and jumps are never repaired (no interpolation, no forward fill: that would invent
    prices). Returns the bars and per-reason drop counts for the manifest.
    """
    drops = {"unsorted_resorted": 0, "duplicate_ts": 0, "bad_price": 0, "ohlc_inconsistent": 0}
    if any(b.ts < a.ts for a, b in zip(bars, bars[1:], strict=False)):
        drops["unsorted_resorted"] = 1
        bars = sorted(bars, key=lambda b: b.ts)  # stable: ties keep file order
    out: list[Bar] = []
    for b in bars:
        if out and b.ts == out[-1].ts:
            drops["duplicate_ts"] += 1
        elif min(b.open, b.high, b.low, b.close) <= 0 or (b.volume is not None and b.volume < 0):
            drops["bad_price"] += 1
        elif not (b.low <= min(b.open, b.close) and b.high >= max(b.open, b.close)):
            drops["ohlc_inconsistent"] += 1
        else:
            out.append(b)
    return out, drops


# ---------------------------------------------------------------- synthetic
def generate(spec: SynthSpec) -> list[Bar]:
    """Seeded synthetic candles. Same spec -> same bars (stdlib Mersenne Twister; prices are
    quantized to 1e-4, so libm differences across platforms would need to straddle a tick)."""
    rng = random.Random(spec.seed)
    px = spec.start_price
    bars: list[Bar] = []
    regime = 0
    for i in range(spec.n):
        if spec.kind == "random_walk":
            mu, sig = 0.0, 0.01
        elif spec.kind == "trend":
            mu, sig = 0.0008, 0.01
        elif spec.kind == "regime":  # sticky two-state chain: calm drift-up vs volatile drift-down
            if rng.random() < 0.01:
                regime ^= 1
            mu, sig = (0.0006, 0.007) if regime == 0 else (-0.0008, 0.02)
        else:  # mean_revert: Ornstein-Uhlenbeck around start_price
            mu, sig = 0.05 * math.log(spec.start_price / px), 0.01
        o = px * math.exp(rng.gauss(0, sig * 0.2))
        c = o * math.exp(mu + sig * rng.gauss(0, 1))
        hi = max(o, c) * (1 + abs(rng.gauss(0, sig * 0.3)))
        lo = min(o, c) * (1 - abs(rng.gauss(0, sig * 0.3)))
        vol = round(math.exp(rng.gauss(9, 0.5))) * QTY_SCALE // 100
        bars.append(
            Bar(
                spec.start_ts + i * spec.dt_seconds,
                to_ticks(o),
                to_ticks(hi),
                to_ticks(lo),
                to_ticks(c),
                vol,
            )
        )
        px = c
    cleaned, _ = clean_bars(bars)  # quantization can only break OHLC at 1-tick level
    return cleaned


# ---------------------------------------------------------------- facade
def resolve_path(path: str, base_dir: Path | None) -> Path:
    """With base_dir set (HTTP API) the file must live inside it; no '..' or symlink escapes."""
    p = Path(path)
    if base_dir is None:
        return p
    root = base_dir.resolve()
    full = (root / p).resolve()
    if not full.is_relative_to(root):
        raise DataError("data path escapes the data directory")
    return full


def load_bars(
    spec: DataSpec, base_dir: Path | None = None, max_bars: int | None = None
) -> tuple[list[Bar], dict[str, Any]]:
    """Load, optionally clean, and return (bars, manifest). Manifest feeds run provenance."""
    manifest: dict[str, Any] = {}
    if spec.synthetic is not None:
        bars = generate(spec.synthetic)
        manifest["source"] = f"synthetic:{spec.synthetic.model_dump_json()}"
        raw_stats: dict[str, int] = {}
    else:
        assert spec.path is not None
        p = resolve_path(spec.path, base_dir)
        if not p.is_file():
            raise DataError(f"data file not found: {spec.path}")
        manifest["source"] = f"file:{spec.path}"
        if spec.format == "parquet":
            bars, raw_stats = read_parquet(p), {}
        elif spec.format == "fred_csv":
            bars, raw_stats = read_fred_csv(p)
        else:
            bars, raw_stats = read_ohlcv_csv(p)
    manifest["raw"] = raw_stats
    lo = _day_ts(spec.start) if spec.start else None
    hi = _day_ts(spec.end) + 86_399 if spec.end else None
    if lo is not None or hi is not None:
        bars = [b for b in bars if (lo is None or b.ts >= lo) and (hi is None or b.ts <= hi)]
    if spec.clean:
        bars, drops = clean_bars(bars)
        manifest["cleaning"] = {k: v for k, v in drops.items() if v}
    elif errs := check_bars(bars).errors:
        raise DataError(f"{len(errs)} data errors, first: {errs[0].detail} (set data.clean: true)")
    if len(bars) < 2:
        raise DataError("fewer than 2 usable bars")
    if max_bars is not None and len(bars) > max_bars:
        raise DataError(f"{len(bars)} bars exceeds limit {max_bars}")
    rep = check_bars(bars)
    manifest.update(
        n_bars=len(bars),
        first_ts=bars[0].ts,
        last_ts=bars[-1].ts,
        quality=rep.counts(),
        sha256=data_sha256(bars),
    )
    return bars, manifest
