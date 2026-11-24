"""HTTP API, CLI, walk-forward, sweeps and report."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from backtestkit.cli import main
from backtestkit.config import RunConfig, SweepConfig, WalkForwardConfig
from backtestkit.report import render
from backtestkit.runner import run_backtest, split_folds, sweep, walk_forward

ROOT = Path(__file__).parents[1]
SYN = {"synthetic": {"kind": "regime", "n": 600, "seed": 4}}


def client(tmp_path: Path) -> TestClient:
    from backtestkit.api import create_app

    return TestClient(create_app(f"sqlite:///{tmp_path / 'db.sqlite'}", str(tmp_path)))


def test_api_run_lifecycle(tmp_path: Path) -> None:
    c = client(tmp_path)
    assert c.get("/healthz").json() == {"status": "ok"}
    r = c.post(
        "/runs",
        json={"data": SYN, "strategy": {"name": "sma_cross", "params": {"fast": 5, "slow": 20}}},
    )
    assert r.status_code == 202
    run = c.get(f"/runs/{r.json()['id']}").json()
    assert run["status"] == "done", run
    assert set(run["metrics"]) == {"net", "gross", "trades", "buy_and_hold_net"}
    assert run["trades"] and len(run["result_sha256"]) == 64
    rep = c.get(f"/runs/{r.json()['id']}/report")
    assert "before costs" in rep.text and "Fill-model assumptions" in rep.text
    assert "backtestkit_runs_total" in c.get("/metrics").text


def test_api_rejects_unknown_strategy_path_escape_and_bad_config(tmp_path: Path) -> None:
    c = client(tmp_path)
    assert c.post("/runs", json={"data": SYN, "strategy": {"name": "os.system"}}).status_code == 422
    bad = {"data": {"path": "../../etc/passwd"}, "strategy": {"name": "buy_and_hold"}}
    assert c.post("/runs", json=bad).status_code == 422
    assert (
        c.post("/runs", json={"data": SYN, "strategy": {"name": "random"}, "evil": 1}).status_code
        == 422
    )
    assert c.get("/runs/does-not-exist").status_code == 404


def test_api_records_failed_runs(tmp_path: Path) -> None:
    c = client(tmp_path)
    r = c.post(
        "/runs", json={"data": {"path": "missing.parquet"}, "strategy": {"name": "buy_and_hold"}}
    )
    run = c.get(f"/runs/{r.json()['id']}").json()
    assert run["status"] == "failed" and "not found" in run["error"]


def test_committed_openapi_matches_app() -> None:
    import os

    old = os.getcwd()
    os.chdir(ROOT)
    try:
        assert main(["openapi", "--check"]) == 0
    finally:
        os.chdir(old)


def test_cli_run_report_replay(tmp_path: Path) -> None:
    cfg = tmp_path / "c.yaml"
    cfg.write_text(json.dumps({"data": SYN, "strategy": {"name": "zscore_revert"}}))
    out, html = tmp_path / "run.json", tmp_path / "r.html"
    assert main(["run", str(cfg), "--out", str(out), "--report", str(html)]) == 0
    assert "after costs" in html.read_text()
    assert main(["replay", str(out)]) == 0
    assert main(["report", str(out), "--out", str(tmp_path / "again.html")]) == 0


def test_example_configs_are_valid() -> None:
    for p in (ROOT / "examples").glob("*.yaml"):
        import yaml

        d = yaml.safe_load(p.read_text())
        model = WalkForwardConfig if "n_folds" in d else SweepConfig if "grid" in d else RunConfig
        model.model_validate(d)


def test_report_shows_net_and_gross_side_by_side() -> None:
    rec = run_backtest(RunConfig.model_validate({"data": SYN, "strategy": {"name": "random"}}))
    page = render(rec)
    assert page.index("net (after costs)") < page.index("gross (before costs)")
    assert "Not financial advice" in page and "<svg" in page


def test_sweep_counts_variants_and_sorts() -> None:
    sc = SweepConfig.model_validate(
        {
            "base": {"data": SYN, "strategy": {"name": "sma_cross"}, "check_causality": False},
            "grid": {"strategy.params.fast": [5, 10], "strategy.params.slow": [30, 60, 90]},
            "metric": "total_return",
        }
    )
    res = sweep(sc)
    assert res["n_variants"] == 6
    vals = [r["metrics"]["net"]["total_return"] for r in res["rows"]]
    assert vals == sorted(vals, reverse=True)


def test_walk_forward_holdout_is_disjoint_and_last() -> None:
    folds, hold = split_folds(1000, 4, 0.2)
    assert hold == 800 and folds[-1][1] <= hold and folds[0][0] == 0
    wc = WalkForwardConfig.model_validate(
        {
            "base": {
                "data": {"synthetic": {"kind": "regime", "n": 1200, "seed": 2}},
                "strategy": {"name": "sma_cross"},
            },
            "grid": {"strategy.params.fast": [5, 10], "strategy.params.slow": [30, 50]},
            "n_folds": 3,
            "warmup_bars": 50,
        }
    )
    res = walk_forward(wc)
    assert len(res["folds"]) == 2 and res["n_variants"] == 4
    for f in res["folds"]:
        assert f["train_range"][1] <= f["test_range"][0]
    assert res["holdout"]["range"][0] >= res["folds"][-1]["test_range"][1]


def test_cli_data_commands(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    pq = tmp_path / "s.parquet"
    assert main(["gen-data", str(pq), "--n", "300"]) == 0
    assert main(["check-data", str(pq)]) == 0
    raw = ROOT / "data" / "raw" / "DCOILWTICO.csv"
    capsys.readouterr()
    assert main(["check-data", str(raw), "--format", "fred_csv"]) == 1  # -37.63 is a bad price
    assert json.loads(capsys.readouterr().out)["counts"]["bad_price"] == 1
