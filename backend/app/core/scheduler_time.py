from datetime import datetime, timedelta, timezone


CANDLE_MINUTES = 15


def bar_minutes(timeframe: str, default: int = 5) -> int:
    raw = (timeframe or "").strip().lower()
    if len(raw) >= 2 and raw[-1] == "m" and raw[:-1].isdigit():
        return max(1, int(raw[:-1]))
    if len(raw) >= 2 and raw[-1] == "h" and raw[:-1].isdigit():
        return max(1, int(raw[:-1]) * 60)
    return default


def okx_bar(timeframe: str, default: str = "5m") -> str:
    """Normalize configured timeframe to OKX's candle-bar spelling.

    OKX documents hourly bars with an upper-case ``H`` (``1H``, ``2H``),
    while configuration is intentionally human-friendly and commonly uses
    lower-case ``h``. Minute bars remain lower-case.
    """
    raw = (timeframe or "").strip()
    if len(raw) >= 2 and raw[-1].lower() == "h" and raw[:-1].isdigit():
        return f"{int(raw[:-1])}H"
    if len(raw) >= 2 and raw[-1].lower() == "m" and raw[:-1].isdigit():
        return f"{int(raw[:-1])}m"
    return default


def next_scan_at(now: datetime, delay_seconds: int = 3, bar_minutes: int = CANDLE_MINUTES) -> datetime:
    """按 UTC K 线边界计算下一次扫描时间，避免 sleep 漂移。"""
    if bar_minutes <= 0:
        bar_minutes = CANDLE_MINUTES
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    aligned_minute = (now.minute // bar_minutes) * bar_minutes
    boundary = now.replace(minute=aligned_minute, second=0, microsecond=0)
    target = boundary + timedelta(minutes=bar_minutes, seconds=delay_seconds)
    if now >= target:
        target += timedelta(minutes=bar_minutes)
    return target


def current_closed_candle_open(now: datetime) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    aligned_minute = (now.minute // CANDLE_MINUTES) * CANDLE_MINUTES
    return now.replace(minute=aligned_minute, second=0, microsecond=0)


def same_candle_open(left: datetime, right: datetime) -> bool:
    """SQLite 常把 timezone-aware 存成 naive UTC，比较时先对齐。"""

    def as_utc_naive(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(second=0, microsecond=0)
        return value.astimezone(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)

    return as_utc_naive(left) == as_utc_naive(right)
