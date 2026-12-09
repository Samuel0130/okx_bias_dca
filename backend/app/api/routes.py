from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.loader import (
    DEFAULT_PROFILE,
    StrategyConfig,
    enabled_profile_names,
    load_strategy_config,
)
from app.config.paths import resolve_strategy_config_path
from app.core.db import get_session
from app.core.settings import Settings, get_settings
from app.market.service import isoformat_z
from app.models.tables import ControlState
from app.services.flatten import FlattenError, flatten_all, flatten_instrument
from app.services.queries import (
    dashboard_payload,
    list_cycles,
    list_equity,
    list_events,
    list_fills,
    performance_payload,
)

router = APIRouter(prefix="/api/v1")


def _config_path(settings: Settings):
    return resolve_strategy_config_path(settings.strategy_config_path)


def _requested_profile(profile: str, settings: Settings) -> str:
    enabled = enabled_profile_names(_config_path(settings))
    if profile in enabled:
        return profile
    if DEFAULT_PROFILE in enabled:
        return DEFAULT_PROFILE
    if enabled:
        return enabled[0]
    raise HTTPException(status_code=503, detail="没有启用的策略")


def config_dep(
    profile: str = DEFAULT_PROFILE,
    settings: Settings = Depends(get_settings),
) -> StrategyConfig:
    profile = _requested_profile(profile, settings)
    config = load_strategy_config(_config_path(settings), profile)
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
        "simulatedTrading": settings.simulated_trading_header,
        "liveTradingEnabled": settings.enable_live_trading,
        "executionPhase": settings.execution_phase,
        "label": settings.venue_label,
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
    from app.exchange.factory import make_exchange_client
    from app.reconciliation.service import ReconciliationService

    client = make_exchange_client(settings)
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
async def fills(profile: str = DEFAULT_PROFILE, session: AsyncSession = Depends(get_session)) -> dict:
    settings = get_settings()
    profile = _requested_profile(profile, settings)
    return {"items": await list_fills(session, profile=profile)}


@router.get("/events")
async def events(session: AsyncSession = Depends(get_session)) -> dict:
    return {"items": await list_events(session)}


@router.get("/equity")
async def equity(profile: str = DEFAULT_PROFILE, session: AsyncSession = Depends(get_session)) -> dict:
    settings = get_settings()
    profile = _requested_profile(profile, settings)
    return {"items": await list_equity(session, profile=profile)}


@router.get("/cycles")
async def cycles(profile: str = DEFAULT_PROFILE, session: AsyncSession = Depends(get_session)) -> dict:
    settings = get_settings()
    profile = _requested_profile(profile, settings)
    return {"items": await list_cycles(session, profile=profile)}


@router.get("/performance")
async def performance(
    session: AsyncSession = Depends(get_session),
    config: StrategyConfig = Depends(config_dep),
) -> dict:
    return await performance_payload(session, config)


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


@router.post("/control/flatten")
async def flatten(
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    config: StrategyConfig = Depends(config_dep),
) -> dict:
    """撤销模拟盘全部挂单并平掉全部 SWAP 仓位。

    控制闸门会在任何交易所动作前提交；只有交易所和本地复核都为零时
    才返回 2xx。失败时保持 ``flattening/pause/stop_new_entries``，避免
    worker 在不完整清理后继续开仓。
    """
    if settings.execution_phase != "demo_order":
        raise HTTPException(status_code=409, detail="当前运行阶段不能执行交易所全平")
    client = None
    try:
        from app.exchange.factory import make_exchange_client

        client = make_exchange_client(settings)
        return await flatten_all(session, client, config)
    except FlattenError as exc:
        detail: dict = {"message": str(exc)}
        detail.update(exc.details)
        raise HTTPException(status_code=409, detail=detail) from exc
    finally:
        if client is not None:
            await client.close()


@router.post("/control/flatten/{inst_id}")
async def flatten_one(
    inst_id: str,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    config: StrategyConfig = Depends(config_dep),
) -> dict:
    """撤销并平掉单个合约的模拟盘仓位，同步清理本地对应周期。"""
    if settings.execution_phase != "demo_order":
        raise HTTPException(status_code=409, detail="当前运行阶段不能执行交易所平仓")
    client = None
    try:
        from app.exchange.factory import make_exchange_client

        client = make_exchange_client(settings)
        return await flatten_instrument(session, client, config, inst_id)
    except FlattenError as exc:
        detail: dict = {"message": str(exc)}
        detail.update(exc.details)
        raise HTTPException(status_code=409, detail=detail) from exc
    finally:
        if client is not None:
            await client.close()
