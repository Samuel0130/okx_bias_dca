from __future__ import annotations

import atexit
import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import select

from app.config.loader import is_bias_entry, is_structure_entry, is_universe_entry, load_all_strategy_profiles
from app.config.paths import resolve_strategy_config_path
from app.core.db import create_schema, get_session_factory
from app.core.decimal_utils import D
from app.core.scheduler_time import bar_minutes, next_scan_at
from app.core.settings import get_settings
from app.exchange.base import ExchangeClient
from app.exchange.factory import make_exchange_client
from app.execution.bill_sync import sync_account_bills
from app.execution.demo_executor import DemoExecutor
from app.execution.fill_sync import ingest_fill
from app.execution.order_state import map_okx_state
from app.market.okx_monthly_universe import apply_bias_universe, ensure_current_universe
from app.models.tables import ControlState, Order, StrategyCycle, StrategyEvent, StrategyLedger
from app.reconciliation.service import ReconciliationService
from app.services.ranking_scan import RankingScanService
from app.websocket.private import OkxPrivateWS
from app.websocket.public import MarketPriceBook, OkxPublicWS

_ENABLED_LEDGERS: set[str] = set()
_UNIVERSE_INST: set[str] = set()
_WORKER_LOCK_PATH = Path(__file__).resolve().parents[2] / "data" / "worker.lock"
_FILL_LOCK = asyncio.Lock()


def _settings_and_profiles():
    settings = get_settings()
    path = resolve_strategy_config_path(settings.strategy_config_path)
    profiles = load_all_strategy_profiles(path)
    for config in profiles.values():
        config.execution_phase = settings.execution_phase
    return settings, profiles


def _enabled_profiles(profiles):
    """只实例化当前明确启用的账本；停用策略不会扫描、订阅或产生新周期。"""
    return {name: config for name, config in profiles.items() if config.enabled}


async def _set_ws(connected: bool, reason: str) -> None:
    print(f"私有 WS: {'已连接' if connected else '断开'} ({reason})", flush=True)
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(ControlState, "global")
        if row is None:
            row = ControlState(id="global", trading_env=get_settings().trading_env)
            session.add(row)
        row.ws_connected = connected
        if not connected:
            row.last_error = reason
        elif row.last_error and "WebSocket" in str(row.last_error):
            row.last_error = None
        await session.commit()


async def _on_ws_message(channel: str, data: list[dict]) -> None:
    factory = get_session_factory()
    async with _FILL_LOCK:
        async with factory() as session:
            if channel == "fills":
                for item in data:
                    await ingest_fill(session, item)
            elif channel == "orders":
                for item in data:
                    cl = item.get("clOrdId")
                    oid = item.get("ordId")
                    order = None
                    if cl:
                        order = await session.scalar(select(Order).where(Order.client_order_id == cl))
                    if order is None and oid:
                        order = await session.scalar(select(Order).where(Order.exchange_order_id == oid))
                    if order is not None:
                        order.status = map_okx_state(str(item.get("state") or ""))
                        order.exchange_order_id = oid or order.exchange_order_id
                        if item.get("accFillSz"):
                            order.filled_sz = D(item["accFillSz"])
            await session.commit()


async def run_scan(services: list[RankingScanService]) -> None:
    factory = get_session_factory()
    ranking_services = [s for s in services if not is_universe_entry(s.config)]
    # 结构/BIAS-only 部署也要刷新 RankingSnapshot，否则看板最新价永久冻结。
    snapshot_service = ranking_services[0] if ranking_services else (services[0] if services else None)
    if snapshot_service is not None:
        try:
            async with factory() as session:
                await snapshot_service.scan(session)
        except Exception as exc:
            print(f"榜单扫描失败: {exc}", flush=True)
    for service in ranking_services:
        async with factory() as session:
            try:
                await service.process_latest_ranking(session)
            except Exception as exc:
                print(f"{service.config.profile_label}: 开仓扫描失败 {exc}", flush=True)


async def run_structure_scan(services: list[RankingScanService]) -> None:
    factory = get_session_factory()
    for service in services:
        if not is_universe_entry(service.config):
            continue
        async with factory() as session:
            try:
                if is_bias_entry(service.config):
                    placed = await service.process_bias_signals(session)
                    label = "BIAS 开仓"
                else:
                    placed = await service.process_structure_signals(session)
                    label = "结构信号开仓"
                if placed:
                    print(f"{service.config.profile_label}: {label} {placed}", flush=True)
            except Exception as exc:
                print(f"{service.config.profile_label}: 扫描失败 {exc}", flush=True)


async def _active_inst_ids() -> set[str]:
    factory = get_session_factory()
    async with factory() as session:
        stmt = select(StrategyCycle.inst_id).where(StrategyCycle.status.notin_(["CLOSED"]))
        if _ENABLED_LEDGERS:
            stmt = (
                stmt.join(StrategyLedger, StrategyCycle.ledger_id == StrategyLedger.id).where(
                    StrategyLedger.name.in_(_ENABLED_LEDGERS)
                )
            )
        wanted = {inst for inst in (await session.scalars(stmt)).all() if inst}
        wanted |= _UNIVERSE_INST
        return wanted


async def apply_book_prices(
    services: list[RankingScanService],
    book: MarketPriceBook,
    *,
    sync_exchange: bool = False,
    client: ExchangeClient | None = None,
) -> None:
    wanted = await _active_inst_ids()
    if not wanted:
        return
    prices, marks = await book.snapshot(wanted)
    if not prices:
        return
    factory = get_session_factory()
    if sync_exchange and client is not None:
        async with _FILL_LOCK:
            async with factory() as session:
                await services[0]._sync_exchange_fills(session)
                try:
                    await sync_account_bills(session, client)
                except Exception:
                    pass
                await session.commit()
    for service in services:
        try:
            async with factory() as session:
                await service.apply_prices(
                    session, prices, marks, sync_exchange=False
                )
        except Exception as exc:
            print(f"{service.config.profile_label}: apply_prices 失败 {exc}", flush=True)


async def rest_price_fallback(
    services: list[RankingScanService],
    client: ExchangeClient,
    book: MarketPriceBook,
) -> None:
    """REST 兜底：补齐 WS 缺口，并顺带同步成交/账单。"""
    wanted = await _active_inst_ids()
    if not wanted:
        return
    try:
        tickers, marks = await asyncio.wait_for(
            asyncio.gather(client.get_tickers("SWAP"), client.get_mark_prices("SWAP")),
            timeout=12.0,
        )
    except Exception as exc:
        print(f"price_rest 拉行情失败: {exc}", flush=True)
        return
    mark_map = {row.get("instId"): D(row.get("markPx") or "0") for row in marks if row.get("instId")}
    for ticker in tickers:
        inst = ticker.get("instId")
        if inst not in wanted or not ticker.get("last"):
            continue
        last = D(ticker["last"])
        mark = mark_map.get(inst) or last
        await book.update(inst, last=last, mark=mark)
    await apply_book_prices(services, book, sync_exchange=True, client=client)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return kernel32.GetLastError() == 5
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _acquire_worker_lock() -> None:
    path = _WORKER_LOCK_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            old = int(path.read_text(encoding="utf-8").strip() or "0")
        except ValueError:
            old = 0
        if old and old != os.getpid() and _pid_alive(old):
            raise RuntimeError(f"worker 已在运行 pid={old}，拒绝重复启动")
    path.write_text(str(os.getpid()), encoding="utf-8")

    def _release() -> None:
        try:
            if path.exists() and path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                path.unlink()
        except OSError:
            pass

    atexit.register(_release)


async def main() -> None:
    _acquire_worker_lock()
    settings = get_settings()
    settings, all_profiles = _settings_and_profiles()
    profiles = _enabled_profiles(all_profiles)
    if not profiles:
        raise RuntimeError("没有启用的策略")
    _ENABLED_LEDGERS.clear()
    _ENABLED_LEDGERS.update(profiles)
    _UNIVERSE_INST.clear()
    for cfg in profiles.values():
        _UNIVERSE_INST.update(cfg.universe or [])
    await create_schema()
    client = make_exchange_client(settings)
    if any(cfg.execution_phase == "demo_order" for cfg in profiles.values()) and not settings.gate_api_key:
        raise RuntimeError("demo_order 需要 Gate API Key")
    try:
        live_ids = {
            str(row.get("instId") or "")
            for row in await client.get_instruments("SWAP")
            if str(row.get("state") or "") == "live"
        }
        changed, snapshot = await ensure_current_universe(gate_live=live_ids)
        if snapshot is not None:
            apply_bias_universe(all_profiles.values(), snapshot.universe)
            apply_bias_universe(profiles.values(), snapshot.universe)
            print(
                f"OKX 月度币池 {snapshot.source_month}: {', '.join(snapshot.universe)}"
                + ("（已更换）" if changed else ""),
                flush=True,
            )
            _UNIVERSE_INST.clear()
            for cfg in profiles.values():
                _UNIVERSE_INST.update(cfg.universe or [])
    except Exception as exc:
        print(f"OKX 月度币池刷新失败，沿用现配置: {exc}", flush=True)
    # BIAS 混合是当前主策略；不要把 YAML 里其它 profile 的短周期当成全局基准。
    base_config = (
        profiles.get("bias_cross")
        or profiles.get("bias")
        or profiles.get("ribbon")
        or next(iter(profiles.values()))
    )
    recon = ReconciliationService(client, base_config)
    factory = get_session_factory()
    async with _FILL_LOCK:
        async with factory() as session:
            run = await recon.run(session, block_trading=True)
            print(f"对账结果: {run.status} {run.notes}", flush=True)
    services = [
        RankingScanService(
            client,
            config,
            executor=DemoExecutor(client, config) if config.execution_phase == "demo_order" else None,
        )
        for config in profiles.values()
    ]

    book = MarketPriceBook()
    apply_lock = asyncio.Lock()
    apply_pending = asyncio.Event()
    bg_tasks: list[asyncio.Task] = []

    async def _on_public_price(inst_id: str, last, mark) -> None:
        apply_pending.set()

    async def _public_status(connected: bool, reason: str) -> None:
        print(f"公开行情 WS: {'已连接' if connected else '断开'} ({reason})", flush=True)

    public_ws = OkxPublicWS(settings, book, on_price=_on_public_price, on_status=_public_status)

    async def apply_loop() -> None:
        """行情推送后合并触发，最快约 0.25s 一轮，避免每 tick 打满 6 个账本。"""
        while True:
            await apply_pending.wait()
            apply_pending.clear()
            async with apply_lock:
                try:
                    await apply_book_prices(services, book, sync_exchange=False)
                except Exception as exc:
                    print(f"ws apply_prices 失败: {exc}", flush=True)
            await asyncio.sleep(0.25)

    async def subscribe_loop() -> None:
        while True:
            try:
                wanted = await _active_inst_ids()
                await public_ws.set_instruments(wanted)
            except Exception as exc:
                print(f"公开行情订阅同步失败: {exc}", flush=True)
            await asyncio.sleep(2)

    ws_task = None
    if base_config.execution_phase == "demo_order":
        private_ws = OkxPrivateWS(settings, _on_ws_message, _set_ws)
        ws_task = asyncio.create_task(private_ws.run_forever())
        print("等待模拟盘私有 WebSocket 登录...", flush=True)
        if not await _wait_ws_connected(25):
            print("私有 WebSocket 未在 25 秒内连上，暂不下单。查看 control.last_error", flush=True)
        else:
            print("私有 WebSocket 已连接", flush=True)
            factory = get_session_factory()
            async with factory() as session:
                for service in services:
                    try:
                        closed = await service.close_unsubmitted_cycles(session)
                        if is_bias_entry(service.config):
                            created = await service.process_bias_signals(session)
                        elif is_structure_entry(service.config):
                            created = await service.process_structure_signals(session)
                        else:
                            created = await service.process_latest_ranking(session)
                        print(
                            f"{service.config.profile_label}: 关闭理论周期 {closed} 个，提交开仓意图 {created} 个",
                            flush=True,
                        )
                    except Exception as exc:
                        print(f"{service.config.profile_label}: 启动扫描失败 {exc}", flush=True)

    bg_tasks.append(asyncio.create_task(public_ws.run_forever()))
    bg_tasks.append(asyncio.create_task(apply_loop()))
    bg_tasks.append(asyncio.create_task(subscribe_loop()))
    print("公开行情 WebSocket 已启动（tickers + mark-price）", flush=True)

    scheduler = AsyncIOScheduler(timezone="UTC")

    async def ranking_job() -> None:
        await run_scan(services)
        # 扫榜后立刻刷新订阅，不必等 2s 订阅循环
        try:
            await public_ws.set_instruments(await _active_inst_ids())
        except Exception:
            pass
        scheduler.add_job(
            ranking_job,
            DateTrigger(run_date=next_scan_at(datetime.now(timezone.utc), base_config.execution_delay_seconds)),
            id="ranking_scan",
            replace_existing=True,
        )

    structure_intervals = sorted(
        {
            bar_minutes(cfg.signal_timeframe, 5)
            for cfg in profiles.values()
            if is_universe_entry(cfg) and cfg.signal_timeframe
        }
    )

    async def structure_job(interval_minutes: int) -> None:
        due = [
            service
            for service in services
            if is_universe_entry(service.config)
            and bar_minutes(service.config.signal_timeframe, 5) == interval_minutes
        ]
        await run_structure_scan(due)
        try:
            await public_ws.set_instruments(await _active_inst_ids())
        except Exception:
            pass
        scheduler.add_job(
            structure_job,
            DateTrigger(
                run_date=next_scan_at(
                    datetime.now(timezone.utc),
                    base_config.execution_delay_seconds,
                    bar_minutes=interval_minutes,
                )
            ),
            args=[interval_minutes],
            id=f"structure_scan_{interval_minutes}m",
            replace_existing=True,
        )

    async def price_rest_job() -> None:
        try:
            await asyncio.wait_for(rest_price_fallback(services, client, book), timeout=25.0)
        except Exception as exc:
            print(f"price_rest 跳过/失败: {exc}", flush=True)

    first = next_scan_at(datetime.now(timezone.utc), base_config.execution_delay_seconds)
    scheduler.add_job(ranking_job, DateTrigger(run_date=first), id="ranking_scan")
    for interval_minutes in structure_intervals:
        first_struct = next_scan_at(
            datetime.now(timezone.utc),
            base_config.execution_delay_seconds,
            bar_minutes=interval_minutes,
        )
        scheduler.add_job(
            structure_job,
            DateTrigger(run_date=first_struct),
            args=[interval_minutes],
            id=f"structure_scan_{interval_minutes}m",
        )
    # REST 降为兜底 + 成交同步，主路径改走公开行情 WS
    scheduler.add_job(
        price_rest_job,
        "interval",
        seconds=10,
        id="price_rest",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=15,
    )

    async def reconcile_job() -> None:
        await _periodic_reconcile(recon)

    scheduler.add_job(
        reconcile_job,
        "interval",
        seconds=60,
        id="reconcile",
        max_instances=1,
        coalesce=True,
    )

    async def monthly_universe_job() -> None:
        try:
            live_ids = {
                str(row.get("instId") or "")
                for row in await client.get_instruments("SWAP")
                if str(row.get("state") or "") == "live"
            }
            changed, snapshot = await ensure_current_universe(gate_live=live_ids)
            if snapshot is None:
                return
            apply_bias_universe(profiles.values(), snapshot.universe)
            apply_bias_universe((service.config for service in services), snapshot.universe)
            _UNIVERSE_INST.clear()
            for cfg in profiles.values():
                _UNIVERSE_INST.update(cfg.universe or [])
            if changed:
                print(f"OKX 月度换仓 {snapshot.source_month}: {', '.join(snapshot.universe)}", flush=True)
                factory = get_session_factory()
                async with factory() as session:
                    session.add(
                        StrategyEvent(
                            event="universe_rotated",
                            payload_json={
                                "sourceMonth": snapshot.source_month,
                                "universe": snapshot.universe,
                                "volumes": snapshot.volumes[:10],
                            },
                            reason=f"OKX {snapshot.source_month} 成交额前五换仓",
                        )
                    )
                    await session.commit()
                try:
                    await public_ws.set_instruments(await _active_inst_ids())
                except Exception:
                    pass
        except Exception as exc:
            print(f"OKX 月度换仓失败: {exc}", flush=True)

    scheduler.add_job(
        monthly_universe_job,
        CronTrigger(day=1, hour=0, minute=15, timezone="UTC"),
        id="okx_monthly_universe",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    try:
        while True:
            await asyncio.sleep(60)
    finally:
        public_ws.stop()
        if ws_task:
            ws_task.cancel()
        for task in bg_tasks:
            task.cancel()
        await client.close()


async def _wait_ws_connected(timeout: float) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(ControlState, "global")
            if row and row.ws_connected:
                return True
            if row and row.last_error:
                print(f"WS 状态: {row.last_error}", flush=True)
        await asyncio.sleep(1)
    return False


async def _periodic_reconcile(recon: ReconciliationService) -> None:
    factory = get_session_factory()
    async with _FILL_LOCK:
        async with factory() as session:
            await recon.run(session)


if __name__ == "__main__":
    asyncio.run(main())
