"""Self-contained HTML report: net vs gross side by side, fill-model assumptions, provenance.

Charts are inline SVG so the report has no JS or plotting dependency and opens offline.
"""

from __future__ import annotations

import html
import json
from datetime import UTC, datetime
from typing import Any

from .core import CASH_SCALE
from .metrics import drawdown

ASSUMPTIONS = [
    "Decisions are made after a bar closes; orders become matchable on bar t + latency_bars "
    "(>= 1). No order can fill at a price from the bar it was decided on.",
    "Market orders fill at the next matchable bar's OPEN, then slippage is applied against the "
    "trader (fixed bps, or bps scaled by order size / bar volume).",
    "Limit orders fill only if the bar trades through the limit (or touches it in 'touch' mode), "
    "at the limit or the better open. No queue position is modelled.",
    "Partial fills are capped at participation x bar volume when both are set; otherwise "
    "liquidity is assumed unlimited.",
    "Fees are basis points of notional (with an optional minimum), rounded up against the trader.",
    "Buys are shrunk to available cash; shorting is off unless allow_short is set. No borrow "
    "costs, funding, dividends, or margin calls are modelled.",
    "Gross figures add back every fee and slippage cost paid; they are the same trades, not a "
    "frictionless re-simulation.",
]

DISCLAIMER = (
    "Results on synthetic or historical data are engineering demos of the engine, not "
    "evidence of a profitable strategy. Not financial advice."
)


def _svg(series: dict[str, list[float]], w: int = 760, h: int = 220) -> str:
    colors = ["#2563eb", "#9ca3af", "#d97706"]
    vals = [v for s in series.values() for v in s]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    out = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img">']
    for (name, s), c in zip(series.items(), colors, strict=False):
        step = max(1, len(s) // w)
        pts = " ".join(
            f"{i * (w - 1) / max(1, len(s) - 1):.1f},{h - 4 - (v - lo) / span * (h - 8):.1f}"
            for i, v in list(enumerate(s))[::step]
        )
        out.append(
            f'<polyline fill="none" stroke="{c}" stroke-width="1.5" points="{pts}">'
            f"<title>{html.escape(name)}</title></polyline>"
        )
    out.append("</svg>")
    legend = " ".join(
        f'<span style="color:{c}">&#9632; {html.escape(n)}</span>'
        for n, c in zip(series, colors, strict=False)
    )
    return "".join(out) + f"<div class=legend>{legend}</div>"


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.4f}"
    return html.escape(str(v))


def _table(cols: dict[str, dict[str, Any]]) -> str:
    names = list(next(iter(cols.values())))
    head = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
    rows = "".join(
        f"<tr><td>{n}</td>"
        + "".join(f"<td>{_fmt(cols[c].get(n, ''))}</td>" for c in cols)
        + "</tr>"
        for n in names
    )
    return f"<table><tr><th></th>{head}</tr>{rows}</table>"


def render(rec: dict[str, Any]) -> str:
    m = rec["metrics"]
    parts = [
        "<!doctype html><meta charset=utf-8><title>BacktestKit report</title><style>"
        "body{font:14px system-ui;max-width:820px;margin:2em auto;padding:0 16px;color:#111}"
        "table{border-collapse:collapse;margin:1em 0}td,th{border:1px solid #ddd;padding:4px 8px;"
        "text-align:right}td:first-child{text-align:left}.legend{font-size:12px}"
        ".warn{background:#fef3c7;padding:8px}</style>",
        f"<h1>Backtest: {html.escape(rec['config']['strategy']['name'])}</h1>",
        f"<p class=warn>{DISCLAIMER}</p>",
        "<h2>After costs vs before costs</h2>",
        _table(
            {
                "net (after costs)": m["net"],
                "gross (before costs)": m["gross"],
                "buy & hold (net)": m["buy_and_hold_net"],
            }
        ),
        "<h2>Trading</h2>",
        _table({"value": m["trades"]}),
        _table({"orders": rec["orders"]}),
    ]
    if "curves" in rec:
        c = rec["curves"]
        net = [e / CASH_SCALE for e in c["equity"]]
        parts += [
            "<h2>Equity</h2>",
            _svg(
                {
                    "net": net,
                    "gross": [e / CASH_SCALE for e in c["gross_equity"]],
                    "buy & hold": [e / CASH_SCALE for e in c["buy_and_hold"]],
                }
            ),
            "<h2>Drawdown (net)</h2>",
            _svg({"drawdown": drawdown(net)}, h=120),
        ]
    parts += [
        "<h2>Fill-model assumptions</h2><ul>"
        + "".join(f"<li>{html.escape(a)}</li>" for a in ASSUMPTIONS)
        + "</ul>",
        "<h2>Reproducibility</h2><pre>"
        + html.escape(
            json.dumps(
                {
                    "data": rec["data"],
                    "code": rec["code"],
                    "seed": rec["seed"],
                    "config_sha256": rec["config_sha256"],
                    "result_sha256": rec["result_sha256"],
                    "causality_cuts_checked": rec["causality_cuts_checked"],
                    "config": rec["config"],
                },
                indent=2,
            )
        )
        + "</pre>",
        f"<p><small>generated {datetime.now(UTC).isoformat(timespec='seconds')}</small></p>",
    ]
    return "\n".join(parts)
