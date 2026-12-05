"""环境与运行时设置。demo=Gate 测试网，live=Gate 实盘。"""

from functools import lru_cache

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.exchange.gate_sign import (
    assert_allowed_rest_base,
    assert_allowed_ws,
    is_live_rest,
    is_live_ws,
    is_testnet_rest,
    is_testnet_ws,
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    app_env: str = Field(default="development")
    trading_env: str = Field(default="live")
    enable_live_trading: bool = Field(default=False)
    execution_phase: str = Field(default="signal_only")

    database_url: str = Field(
        default="postgresql+asyncpg://okx_dca:okx_dca@localhost:5432/okx_dca",
    )
    redis_url: str = Field(default="redis://localhost:6379/0")

    gate_api_key: str = Field(default="")
    gate_api_secret: str = Field(default="")
    gate_rest_base_url: str = Field(default="https://api.gateio.ws")
    gate_ws_url: str = Field(default="wss://fx-ws.gateio.ws/v4/ws/usdt")

    strategy_config_path: str = Field(default="../config/strategy.demo.yaml")
    backend_cors_origins: str = Field(default="http://localhost:3000,http://127.0.0.1:3000")
    log_level: str = Field(default="INFO")

    @field_validator("trading_env")
    @classmethod
    def _env(cls, value: str) -> str:
        if value not in {"demo", "live"}:
            raise RuntimeError(f"非法 TRADING_ENV={value}，允许: demo, live")
        return value

    @field_validator("execution_phase")
    @classmethod
    def _phase(cls, value: str) -> str:
        allowed = {"signal_only", "paper", "demo_order"}
        if value not in allowed:
            raise RuntimeError(f"非法 EXECUTION_PHASE={value}，允许: {sorted(allowed)}")
        return value

    @model_validator(mode="after")
    def _lock_endpoints(self) -> "Settings":
        assert_allowed_rest_base(self.gate_rest_base_url)
        assert_allowed_ws(self.gate_ws_url)
        if self.trading_env == "live":
            if not self.enable_live_trading:
                raise RuntimeError("实盘需要 ENABLE_LIVE_TRADING=true")
            if not is_live_rest(self.gate_rest_base_url):
                raise RuntimeError(f"实盘必须使用 Gate 正式站 REST: {self.gate_rest_base_url}")
            if not is_live_ws(self.gate_ws_url):
                raise RuntimeError(f"实盘必须使用 Gate 正式站 WebSocket: {self.gate_ws_url}")
        else:
            if self.enable_live_trading:
                raise RuntimeError("测试网不能开 ENABLE_LIVE_TRADING")
            if not is_testnet_rest(self.gate_rest_base_url):
                raise RuntimeError(f"测试网必须使用 Gate 测试网 REST: {self.gate_rest_base_url}")
            if not is_testnet_ws(self.gate_ws_url):
                raise RuntimeError(f"测试网必须使用 Gate 测试网 WebSocket: {self.gate_ws_url}")
        return self

    @property
    def cors_origins(self) -> list[str]:
        return [item.strip() for item in self.backend_cors_origins.split(",") if item.strip()]

    @property
    def simulated_trading_header(self) -> str:
        return "0" if self.enable_live_trading else "1"

    @property
    def venue_label(self) -> str:
        return "Gate 实盘" if self.trading_env == "live" else "Gate 测试网"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
