"""규칙 대조: 기록해 둔 신호를 지금의 가격으로 다시 계산해 맞춰 본다 (docs/SLOW_MODE.md 6절).

프로그램이 규칙을 정확히 따랐는지 확인하는 용도다. 어긋나는 흔한 이유는 둘이다:
수정 종가가 나중에 고쳐졌거나(배당·정정), 점검 때 받은 가격이 그날의 최종값이 아니었다.
어느 쪽이든 사람이 알아야 한다. 평균 근처에서 하루 차이로 사고판 것이 되기 때문이다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date

from . import prices, rules
from .daily import PANIC, TREND
from .settings import Pair, SlowConfig


@dataclass(frozen=True)
class Mismatch:
    day: date
    rule: str
    recorded: str
    recomputed: str


def recheck(conn: sqlite3.Connection, cfg: SlowConfig, pair: Pair,
            last_days: int = 30) -> list[Mismatch]:
    """최근 last_days 거래일의 기록을 다시 계산한다. 어긋난 것만 돌려준다."""
    signal = prices.load(conn, pair.signal)
    fear = prices.load(conn, cfg.fear_index)
    if not len(signal) or last_days <= 0:
        return []
    recent = set(signal.days[-last_days:])
    need = cfg.panic.lookback_days + cfg.panic.history_days + 1
    rows = conn.execute(
        "SELECT day, rule, state FROM slow_signals WHERE pair = ? AND rules_hash = ? ORDER BY day",
        (pair.name, cfg.rules_hash(pair))).fetchall()
    out = []
    for row in rows:
        day = date.fromisoformat(row["day"])
        if day not in recent:
            continue
        closes = signal.upto(day).closes
        if row["rule"] == TREND:
            now = rules.trend(closes[-cfg.trend.sma_days:], cfg.trend)
        elif row["rule"] == PANIC:
            now = rules.panic_week(closes[-need:], fear.value_on(day), cfg.panic)
        else:
            continue
        state = now.state if now else "판단 불가"
        if state != row["state"]:
            out.append(Mismatch(day, row["rule"], row["state"], state))
    return out
