"""따라가기 기록: "규칙대로였다면"과 "내 기록"을 날마다 나란히 계산한다 (docs/SLOW_MODE.md 5·6절).

- 규칙대로였다면: 크기를 정한 날부터 규칙을 빠짐없이 따랐을 때의 계좌 가치.
- 내 기록: "했어요"로 적은 일만 반영한 계좌 가치. 건너뛰거나 늦으면 여기서 차이가 난다.

저장하지 않고 가격·약속·할 일에서 그때그때 계산한다 (수정 종가가 바뀌어도 어긋나지 않는다).
크기를 바꾸면 그날부터 새로 센다. 서로 다른 크기의 기록을 한 줄로 잇지 않는다.
다만 고점 대비 하락과 지금까지 잃은 금액은 이어서 센다. 크기를 조금 줄이는 것만으로
"하락 중에는 늘릴 수 없다"와 "견딜 손실"이 처음으로 돌아가면 안 되기 때문이다.
연습과 직접을 바꾸면 그날부터 완전히 새로 센다 (연습의 손익은 실제가 아니다).
금액은 원으로 적지만 환율은 반영하지 않는다 (달러 기준 수익률을 원 금액에 그대로 곱한다).
현금으로 있는 돈의 이자는 0 으로 친다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from datetime import date
from itertools import pairwise
from typing import Any

from . import ledger, marks, prices, rules
from .settings import Pair, SlowConfig
from .sizing import Commitment


@dataclass(frozen=True)
class Point:
    day: date
    value: float


@dataclass(frozen=True)
class Summary:
    value: float
    change: float            # 시작 금액 대비 (비율)
    peak: float
    drawdown: float          # 고점 대비 (0 또는 음수)


def _returns(series: prices.Series, days: tuple[date, ...]) -> list[float]:
    """days 에 맞춘 하루 수익률. 값이 없는 날은 0 (그날은 움직이지 않은 것으로 본다)."""
    px = dict(zip(series.days, series.closes, strict=True))
    out = [0.0]
    for i in range(1, len(days)):
        a, b = px.get(days[i - 1]), px.get(days[i])
        out.append(b / a - 1 if a and b else 0.0)
    return out


def _grow(amount: float, held: list[bool], returns: list[float], cost: float) -> list[float]:
    """held[i] 인 날의 수익률을 곱하고, 사고팔 때마다 비용을 뺀다. 날마다의 금액."""
    out, prev = [], False
    for i, h in enumerate(held):
        if h != prev:
            amount *= 1 - cost
        if h:
            amount *= 1 + returns[i]
        out.append(amount)
        prev = h
    return out


def start_index(days: tuple[date, ...], commitment: Commitment) -> int | None:
    """약속이 적용된 날(또는 그 뒤 첫 거래일)의 위치."""
    for i, d in enumerate(days):
        if d >= commitment.effective_from:
            return i
    return None


def rule_track(cfg: SlowConfig, pair: Pair, c: Commitment, signal: prices.Series,
               hold: prices.Series, panic_hold: prices.Series,
               fear: prices.Series) -> list[Point]:
    """규칙을 빠짐없이 따랐다면. 판단 t일 종가 → t+1일 종가에 실행 → t+2일 수익부터."""
    days = signal.days
    s = start_index(days, c)
    if s is None:
        return []
    n = len(days)
    sma, need = cfg.trend.sma_days, cfg.panic.lookback_days + cfg.panic.history_days + 1
    vix = dict(zip(fear.days, fear.closes, strict=True))

    def state(j: int) -> str | None:
        r = rules.trend(signal.closes[max(0, j + 1 - sma): j + 1], cfg.trend)
        return r.state if r else None

    trend_held = [False] * n
    for i in range(s + 1, n):                       # i-1 일 종가에 실행했어야 한다 (i-1 >= s)
        trend_held[i] = state(i - 2) == rules.HOLD
    panic_held = [False] * n
    busy_until = -1
    for j in range(max(s - 1, need - 1), n):        # j 일 종가의 신호 → j+1 일 종가에 산다
        if j <= busy_until:
            continue
        r = rules.panic_week(signal.closes[j + 1 - need: j + 1], vix.get(days[j]), cfg.panic)
        if r and r.signal:
            for i in range(j + 2, min(n, j + 2 + cfg.panic.hold_days)):
                panic_held[i] = True
            busy_until = j + 1 + cfg.panic.hold_days
    return _combine(cfg, c, days, s, trend_held, panic_held, hold, panic_hold)


def _combine(cfg: SlowConfig, c: Commitment, days: tuple[date, ...], s: int,
             trend_held: list[bool], panic_held: list[bool], hold: prices.Series,
             panic_hold: prices.Series) -> list[Point]:
    part = slice(s, len(days))
    d = days[part]
    trend = _grow(c.trend_amount, trend_held[part], _returns(hold, d), cfg.switch_cost)
    panic = _grow(c.panic_amount, panic_held[part], _returns(panic_hold, d), cfg.switch_cost)
    rest = c.total_amount - c.trend_amount - c.panic_amount
    return [Point(d[i], rest + trend[i] + panic[i]) for i in range(len(d))]


trade_index = ledger.trade_index


def my_track(conn: sqlite3.Connection, cfg: SlowConfig, pair: Pair, c: Commitment,
             signal: prices.Series, hold: prices.Series,
             panic_hold: prices.Series) -> list[Point]:
    """'했어요'로 적은 일만 반영한 기록 (지금의 연습 또는 직접에서 적은 것만)."""
    days = signal.days
    s = start_index(days, c)
    if s is None:
        return []
    n = len(days)
    held = {ledger.TREND: [False] * n, ledger.PANIC: [False] * n}
    done = [t for t in reversed(ledger.tasks(conn, "done", limit=1000, mode=marks.mode(conn)))
            if t.pair == pair.name]
    for sleeve, flags in held.items():
        since: int | None = None
        for t in (x for x in done if x.sleeve == sleeve):
            at = trade_index(t, days)
            if at is None:
                continue
            if t.action == ledger.BUY and since is None:
                since = max(at, s)       # 크기를 바꾸기 전에 산 것은 새 구간의 첫날부터 든 것
            elif t.action == ledger.SELL and since is not None:
                for i in range(since + 1, at + 1):
                    flags[i] = True
                since = None
        if since is not None:
            for i in range(since + 1, n):
                flags[i] = True
    return _combine(cfg, c, days, s, held[ledger.TREND], held[ledger.PANIC], hold, panic_hold)


def summarize(points: list[Point], start_amount: float,
              peak: float | None = None) -> Summary | None:
    """peak: 이 기록이 시작할 때 이미 알고 있던 고점 (앞의 기록에서 이어받은 하락이 있을 때)."""
    if not points:
        return None
    peak = max(peak or start_amount, start_amount)
    for p in points:
        peak = max(peak, p.value)
    last = points[-1].value
    return Summary(last, last / start_amount - 1, peak, min(0.0, last / peak - 1))


def monthly(rule: list[Point], mine: list[Point], start_amount: float) -> list[dict[str, Any]]:
    """달마다의 변화 (그 달의 마지막 거래일 기준). 오늘의 등락은 보여 주지 않는다."""
    out: list[dict[str, Any]] = []
    prev_rule = prev_mine = start_amount
    by_month: dict[str, tuple[float, float]] = {}
    mine_by_day = {p.day: p.value for p in mine}
    for p in rule:
        by_month[p.day.isoformat()[:7]] = (p.value, mine_by_day.get(p.day, start_amount))
    for month, (r, m) in by_month.items():
        out.append({"month": month, "rule": r / prev_rule - 1, "mine": m / prev_mine - 1,
                    "rule_value": r, "mine_value": m})
        prev_rule, prev_mine = r, m
    return out


def _segments(conn: sqlite3.Connection, c: Commitment) -> list[Commitment]:
    """c 까지 이어진 약속들을, 각자가 실제로 쓰인 첫날로 고쳐서 돌려준다 (마지막이 c).

    연습과 직접을 바꾼 날보다 앞의 기록은 잇지 않는다.
    """
    since = marks.mode_day(conn)
    rows = conn.execute("SELECT * FROM slow_commitments WHERE id <= ? ORDER BY id",
                        (c.id,)).fetchall()
    chain = [Commitment(r["id"], date.fromisoformat(r["effective_from"]), r["total_amount"],
                        r["max_loss"], r["trend_weight"], r["panic_weight"], r["pledge"])
             for r in rows if r["id"] != c.id] + [c]
    out: list[Commitment] = []
    for item in chain:
        start = max(item.effective_from, since) if since else item.effective_from
        while out and out[-1].effective_from >= start:      # 쓰이기 전에 바뀐 약속은 뺀다
            out.pop()
        out.append(replace(item, effective_from=start))
    return out


def follow(conn: sqlite3.Connection, cfg: SlowConfig, pair: Pair,
           c: Commitment | None) -> dict[str, Any] | None:
    """지금의 약속으로 센 따라가기 기록. 약속이 없거나 아직 가격이 없으면 None.

    carried_loss: 크기를 바꾸기 전의 기록들에서 잃은 금액 (0 이상). 견딜 손실과 비교할 때는
    이것을 더한다. 내 기록의 고점 대비 하락도 앞의 기록에서 이어받는다.
    """
    if c is None:
        return None
    signal = prices.load(conn, pair.signal)
    hold, panic_hold = prices.load(conn, pair.hold), prices.load(conn, pair.panic_symbol)
    fear = prices.load(conn, cfg.fear_index)
    chain = _segments(conn, c)
    down, lost = 0.0, 0.0            # 앞의 기록들에서 이어받은 하락(비율)과 잃은 금액
    for prev, nxt in pairwise(chain):
        # 새 기록은 시작하는 날의 종가에서 출발한다. 앞의 기록은 그 종가까지 센다.
        at = start_index(signal.days, nxt)
        until = signal.days[at] if at is not None else date.max
        part = [p for p in my_track(conn, cfg, pair, prev, signal, hold, panic_hold)
                if p.day <= until]
        sm = summarize(part, prev.total_amount, prev.total_amount / (1 + down))
        if sm is not None:
            down = sm.drawdown
            lost = max(0.0, lost + prev.total_amount - sm.value)
    c = chain[-1]
    rule = rule_track(cfg, pair, c, signal, hold, panic_hold, fear)
    if not rule:
        return None
    mine = my_track(conn, cfg, pair, c, signal, hold, panic_hold)
    return {"since": rule[0].day, "days": len(rule),
            "rule": summarize(rule, c.total_amount),
            "mine": summarize(mine, c.total_amount, c.total_amount / (1 + down)),
            "carried_loss": lost, "carried_drawdown": down,
            "monthly": monthly(rule, mine, c.total_amount)}
