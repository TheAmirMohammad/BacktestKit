"""Command-line interface. `backtestkit --help` lists commands."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

import yaml

from .config import RunConfig, SweepConfig, SynthSpec, WalkForwardConfig

OPENAPI_PATH = Path("docs/openapi.json")


def _load(path: str) -> dict[str, Any]:
    p = Path(path)
    data = yaml.safe_load(p.read_text())
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: expected a mapping")
    return data


def _write(obj: Any, out: str | None) -> None:
    from .runner import dumps

    text = dumps(obj)
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text + "\n")
        print(f"wrote {out}", file=sys.stderr)
    else:
        print(text)


def _summary(rec: dict[str, Any]) -> str:
    n, g, b = (rec["metrics"][k] for k in ("net", "gross", "buy_and_hold_net"))
    t = rec["metrics"]["trades"]
    return (
        f"{rec['config']['strategy']['name']}: net {n['total_return']:+.2%} "
        f"(gross {g['total_return']:+.2%}, buy&hold {b['total_return']:+.2%}), "
        f"sharpe {n['sharpe']:.2f}, maxDD {n['max_drawdown']:.2%}, fills {t['n_fills']}, "
        f"fees {t['fees_paid']:.2f}, causality cuts {rec['causality_cuts_checked']}, "
        f"result {rec['result_sha256'][:12]}"
    )


def openapi_text() -> str:
    from .api import create_app

    return json.dumps(create_app("sqlite://").openapi(), indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="backtestkit", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run one backtest from a YAML config")
    r.add_argument("config", nargs="?")
    r.add_argument("--config", dest="config_opt", help="same as the positional config")
    r.add_argument("--out", help="write the JSON run record here")
    r.add_argument("--report", help="also write the HTML report here")
    s = sub.add_parser("sweep", help="parameter grid (reports how many variants were tried)")
    s.add_argument("config", nargs="?")
    s.add_argument("--config", dest="config_opt", help="same as the positional config")
    s.add_argument("--out")
    w = sub.add_parser("walkforward", help="rolling walk-forward with an untouched holdout")
    w.add_argument("config", nargs="?")
    w.add_argument("--config", dest="config_opt", help="same as the positional config")
    w.add_argument("--out")
    rep = sub.add_parser("report", help="render the HTML report for a saved run record")
    rep.add_argument("record")
    rep.add_argument("--out", required=True)
    rp = sub.add_parser("replay", help="re-run a saved run record and compare results")
    rp.add_argument("record")
    c = sub.add_parser("check-data", help="data-quality report for a file")
    c.add_argument("path")
    c.add_argument("--format", default="parquet", choices=["parquet", "csv", "fred_csv"])
    g = sub.add_parser("gen-data", help="write a deterministic SYNTHETIC parquet file")
    g.add_argument("out")
    g.add_argument(
        "--kind", default="regime", choices=["random_walk", "trend", "regime", "mean_revert"]
    )
    g.add_argument("--n", type=int, default=2520)
    g.add_argument("--seed", type=int, default=42)
    cv = sub.add_parser("convert", help="convert a CSV to the engine's parquet format")
    cv.add_argument("src")
    cv.add_argument("out")
    cv.add_argument("--format", default="fred_csv", choices=["csv", "fred_csv"])
    sv = sub.add_parser("serve", help="run the HTTP API")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    o = sub.add_parser("openapi", help="print the OpenAPI spec, or --check it against docs/")
    o.add_argument("--check", action="store_true")
    o.add_argument("--write", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd in ("run", "sweep", "walkforward"):
        a.config = a.config or a.config_opt
        if not a.config:
            ap.error("a config file is required")

    from . import data, runner

    if a.cmd == "run":
        cfg = RunConfig.model_validate(_load(a.config))
        rec = runner.run_backtest(cfg)  # data paths are relative to the cwd, as in replay
        print(_summary(rec), file=sys.stderr)
        _write(rec, a.out)
        if a.report:
            from .report import render

            Path(a.report).write_text(render(rec))
            print(f"wrote {a.report}", file=sys.stderr)
    elif a.cmd == "sweep":
        res = runner.sweep(SweepConfig.model_validate(_load(a.config)))
        print(f"tried {res['n_variants']} variants (best-of-N is in-sample)", file=sys.stderr)
        _write(res, a.out)
    elif a.cmd == "walkforward":
        res = runner.walk_forward(WalkForwardConfig.model_validate(_load(a.config)))
        print(
            f"{res['n_variants']} variants x {len(res['folds']) + 1} selections; "
            f"holdout {res['holdout']['metrics']['total_return']:+.2%}",
            file=sys.stderr,
        )
        _write(res, a.out)
    elif a.cmd == "report":
        from .report import render

        Path(a.out).write_text(render(json.loads(Path(a.record).read_text())))
        print(f"wrote {a.out}", file=sys.stderr)
    elif a.cmd == "replay":
        ok, msg = runner.replay(json.loads(Path(a.record).read_text()))
        print(msg)
        return 0 if ok else 1
    elif a.cmd == "check-data":
        p = Path(a.path)
        bars = (
            data.read_parquet(p)
            if a.format == "parquet"
            else data.read_fred_csv(p)[0]
            if a.format == "fred_csv"
            else data.read_ohlcv_csv(p)[0]
        )
        qrep = data.check_bars(bars)
        print(
            json.dumps(
                {
                    "n_bars": len(bars),
                    "counts": qrep.counts(),
                    "first_issues": [dataclasses.asdict(i) for i in qrep.issues[:10]],
                },
                indent=2,
            )
        )
        return 1 if qrep.errors else 0
    elif a.cmd == "gen-data":
        data.write_parquet(a.out, data.generate(SynthSpec(kind=a.kind, n=a.n, seed=a.seed)))
        print(f"wrote {a.out} (SYNTHETIC {a.kind}, n={a.n}, seed={a.seed})", file=sys.stderr)
    elif a.cmd == "convert":
        reader = data.read_fred_csv if a.format == "fred_csv" else data.read_ohlcv_csv
        bars, stats = reader(Path(a.src))
        bars, drops = data.clean_bars(bars)
        data.write_parquet(a.out, bars)
        print(json.dumps({"bars": len(bars), "raw": stats, "cleaning": drops}), file=sys.stderr)
    elif a.cmd == "serve":
        import uvicorn

        from .api import create_app

        uvicorn.run(create_app(), host=a.host, port=a.port)
    elif a.cmd == "openapi":
        text = openapi_text()
        if a.check:
            if not OPENAPI_PATH.exists() or OPENAPI_PATH.read_text() != text:
                print("docs/openapi.json is stale; run `backtestkit openapi --write`")
                return 1
            print("openapi ok")
        elif a.write:
            OPENAPI_PATH.write_text(text)
        else:
            print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
