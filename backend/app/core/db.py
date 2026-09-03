from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.settings import get_settings
from app.models.tables import Base

_engine = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine():
    global _engine
    if _engine is None:
        settings = get_settings()
        url = settings.database_url
        kwargs: dict = {}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
        else:
            kwargs["pool_pre_ping"] = True
        _engine = create_async_engine(url, **kwargs)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(get_engine(), expire_on_commit=False)
    return _session_factory


async def get_session() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


def _ensure_columns(sync_conn) -> None:
    if sync_conn.dialect.name != "sqlite":
        return
    import json

    ledgers = sync_conn.exec_driver_sql("PRAGMA table_info(strategy_ledgers)").fetchall()
    ledger_names = {row[1] for row in ledgers}
    if ledgers and "total_liquidation_fee" not in ledger_names:
        sync_conn.exec_driver_sql(
            "ALTER TABLE strategy_ledgers ADD COLUMN total_liquidation_fee NUMERIC(36, 18) DEFAULT 0 NOT NULL"
        )
    if ledgers and "liquidated_inst_ids" not in ledger_names:
        sync_conn.exec_driver_sql(
            "ALTER TABLE strategy_ledgers ADD COLUMN liquidated_inst_ids JSON DEFAULT '[]' NOT NULL"
        )
        grouped: dict[str, set[str]] = {}
        for ledger_id, inst_id in sync_conn.exec_driver_sql(
            "SELECT ledger_id, inst_id FROM strategy_cycles WHERE close_reason = 'exchange_forced_close'"
        ).fetchall():
            grouped.setdefault(str(ledger_id), set()).add(str(inst_id))
        for ledger_id, insts in grouped.items():
            sync_conn.exec_driver_sql(
                "UPDATE strategy_ledgers SET liquidated_inst_ids = ? WHERE id = ?",
                (json.dumps(sorted(insts)), ledger_id),
            )
    cycles = sync_conn.exec_driver_sql("PRAGMA table_info(strategy_cycles)").fetchall()
    cycle_names = {row[1] for row in cycles}
    if not cycles:
        controls = sync_conn.exec_driver_sql("PRAGMA table_info(control_state)").fetchall()
        control_names = {row[1] for row in controls}
        if controls and "flattening" not in control_names:
            sync_conn.exec_driver_sql(
                "ALTER TABLE control_state ADD COLUMN flattening BOOLEAN DEFAULT 0 NOT NULL"
            )
        return
    if "trail_armed" not in cycle_names:
        sync_conn.exec_driver_sql(
            "ALTER TABLE strategy_cycles ADD COLUMN trail_armed BOOLEAN DEFAULT 0 NOT NULL"
        )
    if "trail_high" not in cycle_names:
        sync_conn.exec_driver_sql("ALTER TABLE strategy_cycles ADD COLUMN trail_high NUMERIC(36, 18)")
    if "trail_stop_price" not in cycle_names:
        sync_conn.exec_driver_sql(
            "ALTER TABLE strategy_cycles ADD COLUMN trail_stop_price NUMERIC(36, 18)"
        )
    if "mark_price" not in cycle_names:
        sync_conn.exec_driver_sql("ALTER TABLE strategy_cycles ADD COLUMN mark_price NUMERIC(36, 18)")
    controls = sync_conn.exec_driver_sql("PRAGMA table_info(control_state)").fetchall()
    control_names = {row[1] for row in controls}
    if controls and "flattening" not in control_names:
        sync_conn.exec_driver_sql(
            "ALTER TABLE control_state ADD COLUMN flattening BOOLEAN DEFAULT 0 NOT NULL"
        )
    # 高频噪音事件：历史 update_take_profit / update_trail 曾把库撑到上百万行
    sync_conn.exec_driver_sql(
        "DELETE FROM strategy_events WHERE event IN ('update_take_profit', 'update_trail')"
    )
    for ddl in (
        "CREATE INDEX IF NOT EXISTS ix_equity_ledger_captured ON equity_snapshots (ledger_id, captured_at)",
        "CREATE INDEX IF NOT EXISTS ix_cycles_ledger_status ON strategy_cycles (ledger_id, status)",
        "CREATE INDEX IF NOT EXISTS ix_cycles_ledger_started ON strategy_cycles (ledger_id, started_at)",
        "CREATE INDEX IF NOT EXISTS ix_events_event_created ON strategy_events (event, created_at)",
    ):
        sync_conn.exec_driver_sql(ddl)


async def create_schema() -> None:
    async with get_engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_columns)
