"""크기를 먼저 정한다 (docs/SLOW_MODE.md 3절).

이 방식에서 결과를 가장 크게 바꾸는 것은 신호가 아니라 얼마를 넣는가다. 그래서 견딜 수 있는
손실에서 거꾸로 계산한다: 넣을 수 있는 최대 비중 = 견딜 손실 ÷ 지난 기록의 가장 깊은 하락.
오른 장의 숫자가 아니라 받을 수 있는 가장 긴 기록의 가장 나빴던 숫자를 쓴다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date

from ..config import next_weekday
from . import history, prices
from .settings import Pair, SlowConfig


class SizingError(ValueError):
    """크기를 받아들일 수 없다 (메시지는 사람이 읽는 문장)."""


@dataclass(frozen=True)
class Worst:
    trend_drawdown: float        # 추세 규칙의 가장 깊은 하락 (양수 비율. 0.75 = −75%)
    panic_trade: float           # 공포 주간 한 번의 가장 큰 손실 (양수 비율)
    since: date | None           # 이 숫자를 계산한 기록의 시작
    synthetic: bool              # 배수 ETF 가 없던 기간을 계산으로 만들어 넣었는가


@dataclass(frozen=True)
class Commitment:
    id: int
    effective_from: date
    total_amount: float
    max_loss: float
    trend_weight: float
    panic_weight: float
    pledge: str

    @property
    def trend_amount(self) -> float:
        return self.total_amount * self.trend_weight

    @property
    def panic_amount(self) -> float:
        return self.total_amount * self.panic_weight


def worst_case(conn: sqlite3.Connection, cfg: SlowConfig, pair: Pair) -> Worst:
    """저장된 가격 전체로 계산한 가장 나빴던 경우. 가격이 없으면 SizingError."""
    signal, hold = prices.load(conn, pair.signal), prices.load(conn, pair.hold)
    if not len(signal) or not len(hold):
        raise SizingError("가격 기록이 없어요. 먼저 `tradebot slow check` 를 한 번 돌려 주세요")
    rate = prices.load(conn, cfg.rate_index)
    trend = history.trend_history(pair, signal, hold, cfg, rate if len(rate) else None)
    if not trend["periods"]:
        raise SizingError("가격 기록이 너무 짧아서 가장 깊은 하락을 계산할 수 없어요")
    whole = trend["periods"][0]["rule"]
    panic = history.panic_history(pair, signal, prices.load(conn, pair.panic_symbol),
                                  prices.load(conn, cfg.fear_index), cfg)
    return Worst(trend_drawdown=-whole.max_drawdown,
                 panic_trade=-(panic["worst"] or 0.0) if panic["n"] else 0.0,
                 since=whole.start, synthetic=bool(trend.get("synthetic")))


def worst_loss(total: float, trend_weight: float, panic_weight: float, worst: Worst) -> float:
    """두 주머니가 지난 기록의 가장 나빴던 일을 함께 겪었을 때의 손실 (원)."""
    return total * (trend_weight * worst.trend_drawdown + panic_weight * worst.panic_trade)


def max_trend_weight(total: float, max_loss: float, panic_weight: float, worst: Worst) -> float:
    """견딜 손실 안에서 추세 주머니에 둘 수 있는 가장 큰 비중 (1% 단위로 내림)."""
    if total <= 0 or worst.trend_drawdown <= 0:
        return 0.0
    room = max_loss / total - panic_weight * worst.panic_trade
    weight = max(0.0, min(1.0 - panic_weight, room / worst.trend_drawdown))
    return int(weight * 100 + 1e-9) / 100


def _row(r: sqlite3.Row) -> Commitment:
    return Commitment(r["id"], date.fromisoformat(r["effective_from"]), r["total_amount"],
                      r["max_loss"], r["trend_weight"], r["panic_weight"], r["pledge"])


def current(conn: sqlite3.Connection, today: date) -> Commitment | None:
    """오늘 적용되는 약속 (없으면 None)."""
    row = conn.execute(
        "SELECT * FROM slow_commitments WHERE effective_from <= ? ORDER BY id DESC LIMIT 1",
        (today.isoformat(),)).fetchone()
    return _row(row) if row else None


def waiting(conn: sqlite3.Connection, today: date) -> Commitment | None:
    """아직 적용되지 않은(다음 거래일을 기다리는) 약속."""
    row = conn.execute(
        "SELECT * FROM slow_commitments WHERE effective_from > ? ORDER BY id DESC LIMIT 1",
        (today.isoformat(),)).fetchone()
    return _row(row) if row else None


def commit(conn: sqlite3.Connection, worst: Worst, today: date, *, total: float, max_loss: float,
           trend_weight: float | None = None, panic_weight: float = 0.0,
           pledge: str = "", drawdown: float = 0.0, block_below: float = 0.10) -> Commitment:
    """크기를 정한다. 견딜 손실을 넘는 크기는 받지 않는다.

    처음 정하는 것과 줄이는 변경은 오늘부터, 늘리는 변경(전체 금액, 견딜 손실, 어느 주머니든
    비중)은 다음 거래일부터 적용한다. 손실을 만회하려고 그날 크기를 키우는 일을 막는다.
    today 는 calendar.slow_day() 로 준다 (미국장이 끝난 뒤의 아침에 넘어가는 하루).
    drawdown: 내 기록이 고점에서 내려와 있는 정도(0 또는 음수). block_below 넘게 내려와
    있으면 늘리는 변경은 받지 않는다.
    """
    if total <= 0 or max_loss <= 0:
        raise SizingError("전체 금액과 견딜 손실은 0보다 커야 해요")
    if max_loss > total:
        raise SizingError("견딜 손실이 전체 금액보다 클 수는 없어요")
    if not 0 <= panic_weight <= 1:
        raise SizingError("공포 주간 주머니의 비중은 0~100% 사이여야 해요")
    panic_weight = round(panic_weight, 4)        # 0.01% 단위. 화면이 보여 준 값과 같아야 한다
    limit = max_trend_weight(total, max_loss, panic_weight, worst)
    trend_weight = limit if trend_weight is None else round(trend_weight, 4)
    if not 0 <= trend_weight <= 1 or trend_weight + panic_weight > 1 + 1e-9:
        raise SizingError("두 주머니의 비중을 합쳐 100%를 넘을 수 없어요")
    loss = worst_loss(total, trend_weight, panic_weight, worst)
    if loss > max_loss * (1 + 1e-9):
        raise SizingError(
            f"이 크기면 지난 기록의 가장 나빴던 경우에 약 {loss:,.0f}원을 잃어요. 견딜 손실로 적은 "
            f"{max_loss:,.0f}원을 넘습니다. 추세 주머니는 {limit:.0%}까지 둘 수 있어요")
    base = current(conn, today)      # 기다리는 약속이 아니라 지금 적용 중인 것과 비교한다
    grows = base is not None and (
        total > base.total_amount + 1e-6 or max_loss > base.max_loss + 1e-6
        or trend_weight > base.trend_weight + 1e-9 or panic_weight > base.panic_weight + 1e-9)
    if grows and drawdown < -block_below:
        raise SizingError(
            f"지금은 내 기록이 고점에서 {-drawdown:.0%} 내려와 있어요. 내려와 있는 동안에는 크기를 "
            "늘릴 수 없어요 (손실을 만회하려고 키우는 것이 가장 흔한 사고예요). 줄이는 것은 돼요")
    same = base is not None and not grows and (
        abs(total - base.total_amount) < 1e-6 and abs(max_loss - base.max_loss) < 1e-6
        and abs(trend_weight - base.trend_weight) < 1e-9
        and abs(panic_weight - base.panic_weight) < 1e-9)
    if same:                         # 약속 문장만 고친 것이다. 따라가기 기록을 새로 세지 않는다
        conn.execute("UPDATE slow_commitments SET pledge = ? WHERE id = ?",
                     (pledge.strip()[:200], base.id))
        conn.execute("DELETE FROM slow_commitments WHERE effective_from > ?",
                     (today.isoformat(),))
        conn.commit()
        return Commitment(base.id, base.effective_from, total, max_loss, trend_weight,
                          panic_weight, pledge.strip()[:200])
    start = next_weekday(today) if grows else today
    conn.execute("DELETE FROM slow_commitments WHERE effective_from > ?", (today.isoformat(),))
    cur = conn.execute(
        "INSERT INTO slow_commitments(effective_from, total_amount, max_loss, trend_weight, "
        "panic_weight, pledge) VALUES (?,?,?,?,?,?)",
        (start.isoformat(), total, max_loss, trend_weight, panic_weight, pledge.strip()[:200]))
    conn.commit()
    return Commitment(cur.lastrowid, start, total, max_loss, trend_weight, panic_weight,
                      pledge.strip()[:200])
