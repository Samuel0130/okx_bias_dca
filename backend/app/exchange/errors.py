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

ORDER_MISSING_CODES = {"51603", "51600"}
RATE_LIMIT_CODES = {"50011", "50013"}


@dataclass(slots=True)
class OkxApiError(Exception):
    code: str
    msg: str
    payload: dict | None = None

    def __str__(self) -> str:
        return f"OKX API 错误 {self.code}: {self.msg}"

    @property
    def retryable(self) -> bool:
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
        )
        return not any(token in lowered for token in blocked)
