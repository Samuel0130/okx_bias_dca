from __future__ import annotations

from dataclasses import dataclass


NON_RETRYABLE_CODES = {
    "1",
    "50000",
    "50014",
    "50101",
    "50102",
    "50103",
    "50104",
    "50105",
    "50111",
    "50113",
    "51000",
    "51001",
    "51008",
    "51020",
    "51121",
    "51131",
    "51400",
}

# 临时维护 / 繁忙：可重试，绝不能永久 halt 交易对。
TRANSIENT_CODES = {
    "50001",  # Service temporarily unavailable
    "50004",
    "50011",
    "50013",
    "50026",
    "51290",  # Trading bot engine currently upgrading
}

ORDER_MISSING_CODES = {"51603", "51600"}
RATE_LIMIT_CODES = {"50011", "50013"}

_TRANSIENT_MSG_TOKENS = (
    "try again later",
    "temporarily",
    "upgrading",
    "service unavailable",
    "system busy",
    "timeout",
)


def is_transient_okx_failure(code: str | None = None, msg: str | None = None) -> bool:
    """交易所临时故障：应稍后重试，不要 halt / 关空周期。"""
    if str(code or "") in TRANSIENT_CODES:
        return True
    lowered = (msg or "").lower()
    return any(token in lowered for token in _TRANSIENT_MSG_TOKENS)


@dataclass(slots=True)
class OkxApiError(Exception):
    code: str
    msg: str
    payload: dict | None = None

    def __str__(self) -> str:
        return f"交易所 API 错误 {self.code}: {self.msg}"

    @property
    def retryable(self) -> bool:
        if is_transient_okx_failure(self.code, self.msg):
            return True
        if self.code in NON_RETRYABLE_CODES:
            return False
        lowered = (self.msg or "").lower()
        blocked = (
            "insufficient",
            "min sz",
            "minimum",
            "parameter",
            "permission",
            "sign",
            "leverage",
            "notional",
            "invalid_argument",
            "auto_size",
        )
        return not any(token in lowered for token in blocked)
