from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router
from app.api import export as _export  # noqa: F401  注册 CSV 导出路由
from app.core.db import create_schema
from app.core.settings import get_settings


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    if settings.trading_env != "demo":
        raise RuntimeError("第一阶段禁止连接真实交易环境")
    await create_schema()
    yield


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="okx-wave-dca", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(router)

    @app.get("/")
    async def root() -> dict:
        return {
            "label": "OKX 模拟盘",
            "ui": "http://127.0.0.1:3000",
            "health": "/api/v1/health",
            "dashboard": "/api/v1/dashboard",
        }

    return app


app = create_app()
