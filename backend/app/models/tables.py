from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

DEC = Numeric(36, 18)


def uuid_str() -> str:
    return str(uuid4())


class Base(DeclarativeBase):
    pass


class StrategyConfigRow(Base):
    __tablename__ = "strategy_configs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    origin: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    config_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StrategyLedger(Base):
    __tablename__ = "strategy_ledgers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    name: Mapped[str] = mapped_column(String(64), nullable=False, default="short", unique=True)
    initial_equity: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    current_equity: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    available_equity: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    used_margin: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    position_notional: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    realized_pnl: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    unrealized_pnl: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    total_fee: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    total_funding: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    total_liquidation_fee: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    liquidated_inst_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    peak_equity: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    max_drawdown: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InstrumentMetadata(Base):
    __tablename__ = "instrument_metadata"

    inst_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    inst_type: Mapped[str] = mapped_column(String(16), nullable=False)
    base_ccy: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    quote_ccy: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    settle_ccy: Mapped[str] = mapped_column(String(32), nullable=False)
    ct_val: Mapped[str] = mapped_column(String(32), nullable=False, default="0")
    ct_mult: Mapped[str] = mapped_column(String(32), nullable=False, default="1")
    ct_type: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    lot_sz: Mapped[str] = mapped_column(String(32), nullable=False, default="1")
    min_sz: Mapped[str] = mapped_column(String(32), nullable=False, default="1")
    tick_sz: Mapped[str] = mapped_column(String(32), nullable=False, default="0.0001")
    max_lmt_sz: Mapped[str] = mapped_column(String(32), nullable=True)
    max_mkt_sz: Mapped[str] = mapped_column(String(32), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    list_time: Mapped[str] = mapped_column(String(32), nullable=True)
    exp_time: Mapped[str] = mapped_column(String(32), nullable=True)
    raw_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RankingSnapshot(Base):
    __tablename__ = "ranking_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    scanned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    candle_open_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False, default="15m")
    source_ts_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items: Mapped[list["RankingItem"]] = relationship(back_populates="snapshot")

    __table_args__ = (UniqueConstraint("candle_open_at", "timeframe", name="uq_ranking_candle"),)


class RankingItem(Base):
    __tablename__ = "ranking_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("ranking_snapshots.id"), nullable=False)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    change_24h: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    last_price: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    open_24h: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    vol_24h: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    vol_ccy_24h: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    quote_volume_est: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    selected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source_ts_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    snapshot: Mapped[RankingSnapshot] = relationship(back_populates="items")

    __table_args__ = (
        UniqueConstraint("snapshot_id", "inst_id", name="uq_ranking_snapshot_inst"),
    )


class StrategyCycle(Base):
    __tablename__ = "strategy_cycles"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    short_id: Mapped[str] = mapped_column(String(12), nullable=False, unique=True)
    ledger_id: Mapped[str] = mapped_column(ForeignKey("strategy_ledgers.id"), nullable=False)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    direction: Mapped[str] = mapped_column(String(16), nullable=False, default="long")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="WATCHING")
    ranking_snapshot_id: Mapped[str | None] = mapped_column(
        ForeignKey("ranking_snapshots.id"), nullable=True
    )
    entry_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    entry_change_24h: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    anchor_price: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    wave_gap_pct: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    max_levels: Mapped[int] = mapped_column(Integer, nullable=False)
    calculation_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    sizing_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    take_profit_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    current_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    average_price: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    mark_price: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    position_contracts: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    take_profit_price: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    trail_armed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    trail_high: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    trail_stop_price: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    close_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    config_snapshot_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    realized_pnl: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    total_fee: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)

    levels: Mapped[list["WaveLevel"]] = relationship(back_populates="cycle")

    __table_args__ = (
        Index("ix_cycles_ledger_status", "ledger_id", "status"),
        Index("ix_cycles_ledger_started", "ledger_id", "started_at"),
    )


class WaveLevel(Base):
    __tablename__ = "wave_levels"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    cycle_id: Mapped[str] = mapped_column(ForeignKey("strategy_cycles.id"), nullable=False)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    level_number: Mapped[int] = mapped_column(Integer, nullable=False)
    target_price: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    trigger_price: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    order_price: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    fill_avg_price: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    target_contracts: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    filled_contracts: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    cycle: Mapped[StrategyCycle] = relationship(back_populates="levels")

    __table_args__ = (UniqueConstraint("cycle_id", "level_number", name="uq_cycle_level"),)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    cycle_id: Mapped[str | None] = mapped_column(ForeignKey("strategy_cycles.id"), nullable=True)
    level_id: Mapped[str | None] = mapped_column(ForeignKey("wave_levels.id"), nullable=True)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    client_order_id: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    exchange_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    position_side: Mapped[str] = mapped_column(String(8), nullable=False, default="long")
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    ord_type: Mapped[str] = mapped_column(String(16), nullable=False, default="market")
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="CREATED")
    target_sz: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    filled_sz: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    avg_px: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    raw_response_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Fill(Base):
    __tablename__ = "fills"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    fill_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"), nullable=True)
    exchange_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    client_order_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    position_side: Mapped[str] = mapped_column(String(8), nullable=False, default="long")
    price: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    size: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    fee: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    fee_currency: Mapped[str] = mapped_column(String(16), nullable=False, default="USDT")
    realized_pnl: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    fill_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw_response_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class AccountBill(Base):
    __tablename__ = "account_bills"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    bill_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    bill_type: Mapped[str] = mapped_column(String(8), nullable=False)
    sub_type: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    pnl: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    fee: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    size: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    bill_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    allocated_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    raw_response_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class Position(Base):
    __tablename__ = "positions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    cycle_id: Mapped[str | None] = mapped_column(ForeignKey("strategy_cycles.id"), nullable=True)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    position_side: Mapped[str] = mapped_column(String(8), nullable=False, default="long")
    contracts: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    avg_px: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    margin: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    notional: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    unrealized_pnl: Mapped[Decimal] = mapped_column(DEC, nullable=False, default=0)
    recognized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PositionSnapshot(Base):
    __tablename__ = "position_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    contracts: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    avg_px: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    mark_px: Mapped[Decimal | None] = mapped_column(DEC, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)


class EquitySnapshot(Base):
    __tablename__ = "equity_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    ledger_id: Mapped[str] = mapped_column(ForeignKey("strategy_ledgers.id"), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    equity: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    realized_equity: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    unrealized_pnl: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    drawdown: Mapped[Decimal] = mapped_column(DEC, nullable=False)
    used_margin: Mapped[Decimal] = mapped_column(DEC, nullable=False)

    __table_args__ = (Index("ix_equity_ledger_captured", "ledger_id", "captured_at"),)


class AccountSnapshot(Base):
    __tablename__ = "account_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    total_eq: Mapped[str] = mapped_column(String(64), nullable=False, default="0")
    raw_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class StrategyEvent(Base):
    __tablename__ = "strategy_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    event: Mapped[str] = mapped_column(String(64), nullable=False)
    inst_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cycle_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")

    __table_args__ = (Index("ix_events_event_created", "event", "created_at"),)


class SystemEvent(Base):
    __tablename__ = "system_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    event: Mapped[str] = mapped_column(String(64), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="INFO")
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uuid_str)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="RUNNING")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    payload_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class ControlState(Base):
    __tablename__ = "control_state"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default="global")
    stop_new_entries: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pause_all: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # 手动全平/部署清理的互斥标志。worker 在该标志期间禁止提交任何新订单。
    flattening: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ws_connected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    strategy_ready: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_reconcile_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    trading_env: Mapped[str] = mapped_column(String(16), nullable=False, default="demo")


class InstrumentGuard(Base):
    __tablename__ = "instrument_guards"

    inst_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    halted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
