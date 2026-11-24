"""HTTP API: submit runs, poll status/metrics/trades, fetch the HTML report.

Runs execute in a FastAPI background task (in process). Only registered strategies by name are
accepted, and data paths are confined to BACKTESTKIT_DATA_DIR.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel

from .config import RunConfig
from .report import render
from .runner import run_backtest
from .store import Store

log = logging.getLogger("backtestkit.api")

RUNS = Counter("backtestkit_runs_total", "Backtest runs by final status", ["status"])
DURATION = Histogram(
    "backtestkit_run_seconds",
    "Wall time per backtest run",
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300),
)
BARS = Counter("backtestkit_bars_processed_total", "Bars replayed by completed runs")


class RunCreated(BaseModel):
    id: str
    status: str


class RunStatus(BaseModel):
    id: str
    status: str
    created_at: str
    error: str | None = None
    result_sha256: str | None = None
    metrics: dict[str, Any] | None = None
    orders: dict[str, int] | None = None
    data: dict[str, Any] | None = None
    trades: list[dict[str, Any]] | None = None


def create_app(
    db_url: str | None = None, data_dir: str | None = None, max_bars: int | None = None
) -> FastAPI:
    store = Store(db_url or os.environ.get("BACKTESTKIT_DB_URL", "sqlite:///backtestkit.db"))
    base = Path(data_dir or os.environ.get("BACKTESTKIT_DATA_DIR", "data")).resolve()
    limit = max_bars or int(os.environ.get("BACKTESTKIT_MAX_BARS", "500000"))
    app = FastAPI(
        title="BacktestKit",
        version="0.1.0",
        description="Event-driven backtesting engine. Results are not financial advice.",
    )

    def execute(rid: str, cfg: RunConfig) -> None:
        store.set_status(rid, "running")
        t0 = time.perf_counter()
        try:
            rec = run_backtest(cfg, base_dir=base, max_bars=limit)
        except Exception as e:  # recorded on the run; the API never crashes on a bad run
            store.set_status(rid, "failed", f"{type(e).__name__}: {e}")
            RUNS.labels("failed").inc()
            log.warning(json.dumps({"event": "run_failed", "run_id": rid, "error": str(e)}))
            return
        store.finish(rid, rec)
        DURATION.observe(time.perf_counter() - t0)
        RUNS.labels("done").inc()
        BARS.inc(rec["data"]["n_bars"])
        log.info(
            json.dumps(
                {
                    "event": "run_done",
                    "run_id": rid,
                    "bars": rec["data"]["n_bars"],
                    "seconds": round(time.perf_counter() - t0, 3),
                }
            )
        )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/runs", status_code=202, response_model=RunCreated)
    def create_run(cfg: RunConfig, bg: BackgroundTasks) -> RunCreated:
        from .strategy import REGISTRY

        if cfg.strategy.name not in REGISTRY:
            raise HTTPException(422, f"unknown strategy; known: {sorted(REGISTRY)}")
        if cfg.data.path is not None:
            p = (base / cfg.data.path).resolve()
            if not p.is_relative_to(base):
                raise HTTPException(422, "data.path must stay inside the data directory")
        rid = store.create("run", cfg.model_dump(mode="json"))
        bg.add_task(execute, rid, cfg)
        return RunCreated(id=rid, status="queued")

    def _get(rid: str) -> dict[str, Any]:
        row = store.get(rid)
        if row is None:
            raise HTTPException(404, "run not found")
        return row

    @app.get("/runs/{rid}", response_model=RunStatus)
    def get_run(rid: str, trades: bool = True) -> RunStatus:
        row = _get(rid)
        rec = row.pop("record") or {}
        return RunStatus(
            **row,
            metrics=rec.get("metrics"),
            orders=rec.get("orders"),
            data=rec.get("data"),
            trades=rec.get("trades") if trades else None,
        )

    @app.get("/runs/{rid}/report", response_class=HTMLResponse)
    def get_report(rid: str) -> str:
        row = _get(rid)
        if row["record"] is None:
            raise HTTPException(409, f"run is {row['status']}")
        return render(row["record"])

    return app
