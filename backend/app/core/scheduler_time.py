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
