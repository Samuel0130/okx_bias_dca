"""环境与运行时设置。第一阶段强制锁定 OKX 模拟盘。"""

from functools import lru_cache

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    app_env: str = Field(default="development")
    trading_env: str = Field(default="demo")
    okx_simulated_trading: str = Field(default="1")
    enable_live_trading: bool = Field(default=False)
    execution_phase: str = Field(default="signal_only")

    database_url: str = Field(
        default="postgresql+asyncpg://okx_dca:okx_dca@localhost:5432/okx_dca",
    )
    redis_url: str = Field(default="redis://localhost:6379/0")

    okx_api_key: str = Field(default="")
    okx_api_secret: str = Field(default="")
    okx_api_passphrase: str = Field(default="")

    okx_rest_base_url: str = Field(default="https://openapi.okx.com")
    okx_ws_public_url: str = Field(default="wss://wspap.okx.com:8443/ws/v5/public")
    okx_ws_private_url: str = Field(default="wss://wspap.okx.com:8443/ws/v5/private")
    okx_ws_business_url: str = Field(default="wss://wspap.okx.com:8443/ws/v5/business")

    strategy_config_path: str = Field(default="../config/strategy.demo.yaml")
    backend_cors_origins: str = Field(default="http://localhost:3000,http://127.0.0.1:3000")
    log_level: str = Field(default="INFO")

    @field_validator("trading_env")
    @classmethod
    def _demo_only(cls, value: str) -> str:
        if value != "demo":
            raise RuntimeError("第一阶段禁止连接真实交易环境")
        return value

    @field_validator("enable_live_trading")
    @classmethod
    def _no_live(cls, value: bool) -> bool:
        if value:
            raise RuntimeError("第一阶段禁止启用实盘交易")
        return value

    @field_validator("okx_simulated_trading")
    @classmethod
    def _simulated_header(cls, value: str) -> str:
        if str(value) != "1":
            raise RuntimeError("第一阶段必须设置 OKX_SIMULATED_TRADING=1")
        return str(value)

    @field_validator("execution_phase")
    @classmethod
    def _phase(cls, value: str) -> str:
        allowed = {"signal_only", "paper", "demo_order"}
        if value not in allowed:
            raise RuntimeError(f"非法 EXECUTION_PHASE={value}，允许: {sorted(allowed)}")
        return value

    @model_validator(mode="after")
    def _lock_demo_endpoints(self) -> "Settings":
        forbidden_ws = (
            "wss://ws.okx.com",
            "wss://wsaws.okx.com",
        )
        for url in (self.okx_ws_public_url, self.okx_ws_private_url, self.okx_ws_business_url):
            lowered = url.lower()
            if any(lowered.startswith(prefix) for prefix in forbidden_ws):
                raise RuntimeError(f"禁止使用实盘 WebSocket 地址: {url}")
            if "wspap.okx.com" not in lowered:
                raise RuntimeError(f"第一阶段 WebSocket 必须使用模拟盘 wspap.okx.com: {url}")
        return self

    @property
    def cors_origins(self) -> list[str]:
        return [item.strip() for item in self.backend_cors_origins.split(",") if item.strip()]

    @property
    def simulated_trading_header(self) -> str:
        return "1"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    if settings.trading_env != "demo":
        raise RuntimeError("第一阶段禁止连接真实交易环境")
    return settings
