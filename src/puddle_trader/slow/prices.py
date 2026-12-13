"""일별 가격: 받아 오기, 저장, 꺼내기.

하루에 한 번, 종가만 있으면 된다. 지금 받는 곳은 야후 파이낸스 하나다. 공식 제공 API 가
아니어서 바뀌거나 막힐 수 있다. 받지 못한 날은 판단하지 않는다 (daily.check).
요청에는 종목 코드 말고 아무것도 넣지 않는다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Protocol
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx


class PriceError(Exception):
    """가격을 받지 못했다."""


@dataclass(frozen=True)
class DayPrice:
    day: date
    close: float
    adj_close: float


@dataclass(frozen=True)
class Series:
    """한 종목의 일별 수정 종가 (시간순)."""
    symbol: str
    days: tuple[date, ...]
    closes: tuple[float, ...]

    def __len__(self) -> int:
        return len(self.days)

    def upto(self, day: date) -> Series:
        """day 까지(포함)만 남긴다."""
        n = sum(1 for d in self.days if d <= day)
        return Series(self.symbol, self.days[:n], self.closes[:n])

    def value_on(self, day: date) -> float | None:
        try:
            return self.closes[self.days.index(day)]
        except ValueError:
            return None


class PriceSource(Protocol):
    name: str

    def daily(self, symbol: str) -> tuple[list[DayPrice], str]:
        """(일별 가격 전체, 그 종목 거래소의 시간대 이름)."""


class YahooDaily:
    name = "yahoo"

    def __init__(self, http: httpx.Client | None = None,
                 base_url: str = "https://query1.finance.yahoo.com"):
        self._http = http or httpx.Client(timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        self._base = base_url.rstrip("/")

    def daily(self, symbol: str) -> tuple[list[DayPrice], str]:
        url = f"{self._base}/v8/finance/chart/{quote(symbol, safe='')}"
        params = {"interval": "1d", "period1": "0",
                  "period2": str(int(datetime.now(timezone.utc).timestamp()))}
        try:
            res = self._http.get(url, params=params)
            body = res.json()
            result = (body.get("chart") or {}).get("result") or []
        except (httpx.HTTPError, ValueError) as exc:
            raise PriceError(f"{symbol}: {type(exc).__name__}") from exc
        if res.status_code != 200 or not result:
            raise PriceError(f"{symbol}: 응답 {res.status_code}")
        data = result[0]
        tz_name = (data.get("meta") or {}).get("exchangeTimezoneName") or "America/New_York"
        tz = ZoneInfo(tz_name)
        quote_ = ((data.get("indicators") or {}).get("quote") or [{}])[0]
        closes = quote_.get("close") or []
        adj = (((data.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose")
               or closes)
        rows: dict[date, DayPrice] = {}
        for i, ts in enumerate(data.get("timestamp") or []):
            if i >= len(closes) or closes[i] is None or adj[i] is None:
                continue
            day = datetime.fromtimestamp(int(ts), tz).date()
            rows[day] = DayPrice(day, float(closes[i]), float(adj[i]))
        if not rows:
            raise PriceError(f"{symbol}: 가격이 비어 있음")
        return [rows[d] for d in sorted(rows)], tz_name


def default_source(name: str = "yahoo") -> PriceSource:
    if name != "yahoo":
        raise PriceError(f"알 수 없는 가격 출처: {name}")
    return YahooDaily()


def finished(rows: list[DayPrice], tz_name: str, now: datetime, close: time = time(16, 0),
             grace_minutes: int = 20) -> list[DayPrice]:
    """아직 끝나지 않은 오늘의 봉을 뺀다.

    장중에 받으면 마지막 줄이 '지금 가격'이다. 그것으로 판단하면 종가로 판단한다는 규칙이
    깨진다. 그 시장 시각으로 장 마감 + grace_minutes 가 지나야 오늘 것을 쓴다.
    """
    local = now.astimezone(ZoneInfo(tz_name))
    done_at = datetime.combine(local.date(), close, tzinfo=local.tzinfo) + timedelta(
        minutes=grace_minutes)
    if rows and rows[-1].day >= local.date() and local < done_at:
        return [r for r in rows if r.day < local.date()]
    return rows


def store(conn: sqlite3.Connection, symbol: str, rows: list[DayPrice], source: str) -> None:
    """한 종목의 가격을 통째로 바꿔 넣는다.

    수정 종가는 배당이 나올 때마다 과거 값이 함께 달라지므로, 덧붙이지 않고 다시 쓴다.
    """
    conn.execute("DELETE FROM slow_prices WHERE symbol = ?", (symbol,))
    conn.executemany(
        "INSERT INTO slow_prices(symbol, day, close, adj_close, source) VALUES (?,?,?,?,?)",
        [(symbol, r.day.isoformat(), r.close, r.adj_close, source) for r in rows])


def load(conn: sqlite3.Connection, symbol: str) -> Series:
    rows = conn.execute("SELECT day, adj_close FROM slow_prices WHERE symbol = ? ORDER BY day",
                        (symbol,)).fetchall()
    return Series(symbol, tuple(date.fromisoformat(r[0]) for r in rows),
                  tuple(float(r[1]) for r in rows))


def refresh(conn: sqlite3.Connection, source: PriceSource, symbols: list[str],
            now: datetime) -> dict[str, str]:
    """종목들의 가격을 새로 받는다. 반환: 받지 못한 종목 → 이유 (전부 받았으면 빈 dict).

    하나라도 실패하면 그 종목의 저장된 값은 건드리지 않는다.
    """
    failed: dict[str, str] = {}
    for symbol in symbols:
        try:
            rows, tz_name = source.daily(symbol)
        except PriceError as exc:
            failed[symbol] = str(exc)
            continue
        store(conn, symbol, finished(rows, tz_name, now), source.name)
    conn.commit()
    return failed
