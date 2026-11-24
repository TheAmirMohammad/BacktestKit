"""Results store: runs, trades and metrics. PostgreSQL in compose, SQLite by default."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Float, ForeignKey, Integer, String, Text, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


class Base(DeclarativeBase):
    pass


class RunRow(Base):
    __tablename__ = "runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # run | sweep | walkforward
    status: Mapped[str] = mapped_column(String(16))  # queued | running | done | failed
    created_at: Mapped[str] = mapped_column(String(32))
    config: Mapped[dict[str, Any]] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    record: Mapped[str | None] = mapped_column(Text, nullable=True)  # full JSON record


class TradeRow(Base):
    __tablename__ = "trades"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    bar: Mapped[int] = mapped_column(Integer)
    ts: Mapped[int] = mapped_column(BigInteger)
    side: Mapped[str] = mapped_column(String(4))
    qty: Mapped[float] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float)
    fee: Mapped[float] = mapped_column(Float)


class MetricRow(Base):
    __tablename__ = "metrics"
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    scope: Mapped[str] = mapped_column(String(24), primary_key=True)  # net | gross | ...
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    value: Mapped[float] = mapped_column(Float)


class Store:
    def __init__(self, url: str) -> None:
        self.engine = create_engine(url)
        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(self.engine)

    def create(self, kind: str, config: dict[str, Any]) -> str:
        rid = str(uuid.uuid4())
        with self.session.begin() as s:
            s.add(
                RunRow(
                    id=rid,
                    kind=kind,
                    status="queued",
                    config=config,
                    created_at=datetime.now(UTC).isoformat(timespec="seconds"),
                )
            )
        return rid

    def set_status(self, rid: str, status: str, error: str | None = None) -> None:
        with self.session.begin() as s:
            row = s.get(RunRow, rid)
            if row is not None:
                row.status, row.error = status, error

    def finish(self, rid: str, record: dict[str, Any]) -> None:
        with self.session.begin() as s:
            row = s.get(RunRow, rid)
            if row is None:
                return
            row.status = "done"
            row.result_sha256 = record.get("result_sha256")
            row.record = json.dumps(record)
            for t in record.get("trades", []):
                s.add(
                    TradeRow(
                        run_id=rid,
                        bar=t["bar"],
                        ts=t["ts"],
                        side=t["side"],
                        qty=t["qty"],
                        price=t["price"],
                        fee=t["fee"],
                    )
                )
            for scope, vals in record.get("metrics", {}).items():
                for name, v in vals.items():
                    s.add(MetricRow(run_id=rid, scope=scope, name=name, value=float(v)))

    def get(self, rid: str) -> dict[str, Any] | None:
        with Session(self.engine) as s:
            row = s.get(RunRow, rid)
            if row is None:
                return None
            return {
                "id": row.id,
                "kind": row.kind,
                "status": row.status,
                "created_at": row.created_at,
                "error": row.error,
                "result_sha256": row.result_sha256,
                "record": json.loads(row.record) if row.record else None,
            }
