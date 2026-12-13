"""관심종목이 이 규칙에 맞는 종목인지 미리 가려 본다 (알려 줄 뿐, 막지는 않는다).

이 전략은 +0.9% 안팎의 작은 움직임을 노린다. 그래서 종목 자체의 '거래 비용'이 크면
규칙이 맞아도 남지 않는다. 사기 전에 알 수 있는 것 세 가지를 본다:

- 가격 한 칸(호가 단위)이 가격의 몇 %인가. 사고팔 때 한 칸씩 불리하게 체결된다고 보므로,
  한 칸이 크면 왕복으로 그 두 배를 먼저 잃고 시작한다.
- 1분에 거래되는 금액이 주문 금액에 비해 충분한가. 적으면 원하는 가격에 사고팔기 어렵다.
- 레버리지·인버스 상품인가. 하루 변동이 커서 좁은 손절과 맞지 않고, 오래 들면 불리하다.
"""
from __future__ import annotations

import sqlite3
from statistics import median
from typing import Any

from .costs import krx_tick_size

MAX_TICK_RATE = 0.0010          # 가격 한 칸이 가격의 0.10% 이하
MIN_MINUTE_VALUE_MULTIPLE = 10  # 1분 거래대금(중앙값)이 1회 주문 금액의 10배 이상
LEVERAGED_WORDS = ("레버리지", "인버스", "곱버스", "2X", "3X", "-1X", "울트라")


def tick_rate(price: float, security_type: str | None = "STOCK") -> float:
    return krx_tick_size(price, security_type) / price


def is_leveraged(name: str | None) -> bool:
    upper = (name or "").upper().replace(" ", "")
    return any(word in upper for word in LEVERAGED_WORDS)


def last_price(conn: sqlite3.Connection, symbol_id: str) -> float | None:
    row = conn.execute("SELECT close FROM candles WHERE symbol_id = ? AND interval = '1m' "
                       "ORDER BY timestamp DESC LIMIT 1", (symbol_id,)).fetchone()
    return float(row["close"]) if row else None


def minute_value(conn: sqlite3.Connection, symbol_id: str, bars: int = 1900) -> float | None:
    """최근 1분봉들(약 5거래일)의 거래대금 중앙값. 기록이 없으면 None."""
    rows = conn.execute("SELECT close, volume FROM candles WHERE symbol_id = ? "
                        "AND interval = '1m' ORDER BY timestamp DESC LIMIT ?",
                        (symbol_id, bars)).fetchall()
    if len(rows) < 30:
        return None
    return float(median(r["close"] * r["volume"] for r in rows))


def check(*, market: str, name: str | None, price: float | None,
          security_type: str | None = "STOCK", minute_value: float | None = None,
          order_amount: float = 0.0) -> dict[str, Any]:
    """한 종목의 점검 결과. notes: 화면에 그대로 보여줄 문장들 (없으면 걸리는 것이 없다).

    checked: 가격을 알아서 점검할 수 있었는가. 미국 종목은 호가 단위가 달라 보지 않는다.
    """
    notes: list[str] = []
    if is_leveraged(name):
        notes.append("레버리지·인버스 상품이에요. 하루 변동이 커서 좁은 손절과 맞지 않아요")
    if market != "KR" or not price or price <= 0:
        return {"checked": False, "tick_rate": None, "notes": notes}
    rate = tick_rate(price, security_type)
    if rate > MAX_TICK_RATE + 1e-12:
        notes.append(f"가격 한 칸이 가격의 {rate * 100:.2f}%예요. 사고팔 때마다 그만큼 불리해서 "
                     f"남기기 어려워요 (권장 {MAX_TICK_RATE * 100:.2f}% 이하)")
    if minute_value is not None and order_amount > 0 and \
            minute_value < MIN_MINUTE_VALUE_MULTIPLE * order_amount:
        notes.append("1분에 거래되는 금액이 주문 금액에 비해 적어요. 원하는 가격에 사고팔기 "
                     "어려울 수 있어요")
    return {"checked": True, "tick_rate": rate, "notes": notes}


def check_symbols(conn: sqlite3.Connection, symbols: list[dict[str, Any]],
                  order_amount: float, prices: dict[str, float] | None = None) -> list[dict]:
    """관심종목 목록 전체를 점검한다. prices: 방금 본 가격(있으면 저장된 분봉보다 먼저 쓴다)."""
    types = {r["id"]: r["security_type"] for r in conn.execute(
        "SELECT id, security_type FROM symbols")}
    out = []
    for s in symbols:
        market, code = str(s.get("market", "KR")), str(s["code"])
        sid = f"{market}:{code}"
        price = (prices or {}).get(sid) or last_price(conn, sid)
        out.append(check(market=market, name=s.get("name"), price=price,
                         security_type=types.get(sid),
                         minute_value=minute_value(conn, sid), order_amount=order_amount))
    return out
