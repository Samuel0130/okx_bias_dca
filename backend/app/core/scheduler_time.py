from datetime import datetime, timedelta, timezone


CANDLE_MINUTES = 15


def next_scan_at(now: datetime, delay_seconds: int = 3) -> datetime:
    """按 UTC 15 分钟边界计算下一次扫描时间，避免 sleep(900) 漂移。"""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    aligned_minute = (now.minute // CANDLE_MINUTES) * CANDLE_MINUTES
    boundary = now.replace(minute=aligned_minute, second=0, microsecond=0)
    target = boundary + timedelta(minutes=CANDLE_MINUTES, seconds=delay_seconds)
    if now >= target:
        target += timedelta(minutes=CANDLE_MINUTES)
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
