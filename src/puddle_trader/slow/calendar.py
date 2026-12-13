"""거래일 달력. "다음 거래일"을 알림에 적을 때 쉬는 날을 건너뛰기 위한 것이다.

미국 시장(뉴욕증권거래소)의 정해진 휴장일만 계산한다. 갑자기 쉬는 날(국장일, 재해)은 알 수
없다. 그런 날에는 적힌 날짜가 하루 어긋날 수 있다. 가격 기록은 실제로 거래된 날만 담고
있으므로 신호 계산에는 영향이 없다.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

US = "us"
_NEW_YORK = ZoneInfo("America/New_York")
_KST = ZoneInfo("Asia/Seoul")
DAY_STARTS = time(7, 30)      # 천천히의 하루는 한국 시간 이 시각에 넘어간다 (미국장이 끝난 뒤)


def slow_day(now: datetime | None = None) -> date:
    """크기에 대한 약속이 쓰는 '오늘'. 자정이 아니라 미국장이 끝난 뒤의 아침에 넘어간다.

    자정에 넘기면 밤에 늘린 크기가 몇 분 뒤, 같은 미국장 안에서 적용된다. 늘리는 변경은
    장이 한 번 끝난 뒤에 적용한다는 약속을 지키려는 것이다.
    """
    local = (now or datetime.now(_KST)).astimezone(_KST)
    start = datetime.combine(local.date(), DAY_STARTS, tzinfo=_KST)
    return local.date() if local >= start else local.date() - timedelta(days=1)


def _easter(year: int) -> date:
    """부활절 (그레고리력 계산법)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    j, k = c // 4, c % 4
    m = (a + 11 * h) // 319
    r = (2 * e + 2 * j - k - h + m + 32) % 7
    month = (h - m + r + 90) // 25
    day = (h - m + r + month + 19) % 32
    return date(year, month, day)


def _nth(year: int, month: int, weekday: int, n: int) -> date:
    """그 달의 n번째 weekday (월=0). n=-1 이면 마지막."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day: date, saturday_to_friday: bool = True) -> date | None:
    """주말에 걸린 휴일이 옮겨지는 날. 토요일은 금요일, 일요일은 월요일."""
    if day.weekday() == 5:
        return day - timedelta(days=1) if saturday_to_friday else None
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


@lru_cache(maxsize=64)
def us_holidays(year: int) -> frozenset[date]:
    days = [
        _observed(date(year, 1, 1), saturday_to_friday=False),   # 새해 (토요일이면 쉬지 않는다)
        _nth(year, 1, 0, 3),                                     # 마틴 루서 킹의 날
        _nth(year, 2, 0, 3),                                     # 대통령의 날
        _easter(year) - timedelta(days=2),                       # 성금요일
        _nth(year, 5, 0, -1),                                    # 현충일
        _observed(date(year, 7, 4)),                             # 독립기념일
        _nth(year, 9, 0, 1),                                     # 노동절
        _nth(year, 11, 3, 4),                                    # 추수감사절
        _observed(date(year, 12, 25)),                           # 성탄절
    ]
    if year >= 2022:
        days.append(_observed(date(year, 6, 19)))                # 준틴스
    return frozenset(d for d in days if d is not None)


def is_market_day(day: date, calendar: str = US) -> bool:
    if day.weekday() >= 5:
        return False
    return not (calendar == US and day in us_holidays(day.year))


def next_market_day(day: date, calendar: str = US) -> date:
    """day 다음의 첫 거래일. calendar 가 us 가 아니면 평일만 따진다."""
    nxt = day + timedelta(days=1)
    while not is_market_day(nxt, calendar):
        nxt += timedelta(days=1)
    return nxt


def last_finished_day(now: datetime, calendar: str = US, close: time = time(16, 0),
                      grace_minutes: int = 20) -> date | None:
    """지금 시각에 종가가 나와 있어야 하는 가장 최근 거래일. 미국 달력이 아니면 None."""
    if calendar != US:
        return None
    local = now.astimezone(_NEW_YORK)
    day = local.date()
    done = datetime.combine(day, close, tzinfo=_NEW_YORK) + timedelta(minutes=grace_minutes)
    if local < done:
        day -= timedelta(days=1)
    while not is_market_day(day, calendar):
        day -= timedelta(days=1)
    return day
