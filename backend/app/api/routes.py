from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.loader import STRATEGY_PROFILES, StrategyConfig, load_strategy_config
from app.config.paths import resolve_strategy_config_path
from app.core.db import get_session
from app.core.settings import Settings, get_settings
from app.market.service import isoformat_z
from app.models.tables import ControlState
from app.services.queries import dashboard_payload, list_cycles, list_equity, list_events, list_fills

router = APIRouter(prefix="/api/v1")


def config_dep(
    profile: str = "short",
    settings: Settings = Depends(get_settings),
) -> StrategyConfig:
    if profile not in STRATEGY_PROFILES:
        profile = "short"
    config = load_strategy_config(resolve_strategy_config_path(settings.strategy_config_path), profile)
    config.execution_phase = settings.execution_phase
    return config


@router.get("/health")
async def health(
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    control = await session.get(ControlState, "global")
    return {
        "ok": True,
        "tradingEnv": settings.trading_env,
        "simulatedTrading": settings.okx_simulated_trading,
        "liveTradingEnabled": settings.enable_live_trading,
        "executionPhase": settings.execution_phase,
        "label": "OKX 模拟盘",
        "strategyReady": bool(control.strategy_ready) if control else False,
        "wsConnected": bool(control.ws_connected) if control else False,
        "lastReconcileAt": isoformat_z(control.last_reconcile_at) if control else None,
        "lastError": control.last_error if control else None,
    }


@router.post("/control/reconcile")
async def reconcile_now(
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    config: StrategyConfig = Depends(config_dep),
) -> dict:
    from app.exchange.okx_demo import OkxDemoClient
    from app.reconciliation.service import ReconciliationService

    client = OkxDemoClient(settings)
    service = ReconciliationService(client, config)
    run = await service.run(session)
    await client.close()
    return {"status": run.status, "notes": run.notes}


@router.get("/dashboard")
async def dashboard(
    session: AsyncSession = Depends(get_session),
    config: StrategyConfig = Depends(config_dep),
) -> dict:
    return await dashboard_payload(session, config)


@router.get("/config")
async def read_config(config: StrategyConfig = Depends(config_dep)) -> dict:
    return config.public_view()


@router.get("/fills")
async def fills(profile: str = "short", session: AsyncSession = Depends(get_session)) -> dict:
    if profile not in STRATEGY_PROFILES:
        profile = "short"
    return {"items": await list_fills(session, profile=profile)}


@router.get("/events")
async def events(session: AsyncSession = Depends(get_session)) -> dict:
    return {"items": await list_events(session)}


@router.get("/equity")
async def equity(profile: str = "short", session: AsyncSession = Depends(get_session)) -> dict:
    if profile not in STRATEGY_PROFILES:
        profile = "short"
    return {"items": await list_equity(session, profile=profile)}


@router.get("/cycles")
async def cycles(profile: str = "short", session: AsyncSession = Depends(get_session)) -> dict:
    if profile not in STRATEGY_PROFILES:
        profile = "short"
    return {"items": await list_cycles(session, profile=profile)}


@router.post("/control/stop-new-entries")
async def stop_new_entries(
    enabled: bool = True,
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await session.get(ControlState, "global")
    if row is None:
        row = ControlState(id="global")
        session.add(row)
    row.stop_new_entries = enabled
    await session.commit()
    return {"stopNewEntries": row.stop_new_entries, "note": "停止不会自动平仓"}


@router.post("/control/pause-all")
async def pause_all(
    enabled: bool = True,
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await session.get(ControlState, "global")
    if row is None:
        row = ControlState(id="global")
        session.add(row)
    row.pause_all = enabled
    await session.commit()
    return {"pauseAll": row.pause_all, "note": "暂停所有策略，不会自动平仓"}
