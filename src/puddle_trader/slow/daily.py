"""하루 한 번의 점검: 가격을 받고 → 규칙을 계산하고 → 저장하고 → 무엇이 바뀌었는지 말한다.

이 단계에서는 알려 주기만 한다 (할 일 목록과 알림은 다음 단계).
가격을 받지 못하면 판단하지 않는다. 전날 값으로 대신 판단하지 않는다.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any

from . import calendar, prices, rules
from .settings import Pair, SlowConfig

TREND, PANIC = "trend", "panic_week"
STATE_TEXT = {rules.HOLD: "들고 있기", rules.CASH: "현금으로 있기"}


@dataclass
class PairResult:
    pair: Pair
    day: date | None = None                 # 판단에 쓴 마지막 종가의 날짜
    trend: rules.TrendReading | None = None
    trend_changed: list[tuple[date, str]] = field(default_factory=list)   # 이번에 새로 기록된 변화
    panic: rules.PanicReading | None = None
    panic_days: list[date] = field(default_factory=list)                  # 이번에 새로 난 신호
    first_run: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass
class CheckResult:
    ok: bool
    failed: dict[str, str] = field(default_factory=dict)     # 받지 못한 종목 → 이유
    pairs: list[PairResult] = field(default_factory=list)
    incomplete: bool = False  # 나와 있어야 하는 값이 아직 없다 (나중에 다시 점검해야 한다)


def _last_state(conn: sqlite3.Connection, rule: str, pair: str,
                rules_hash: str) -> tuple[date, str] | None:
    row = conn.execute(
        "SELECT day, state FROM slow_signals WHERE rule = ? AND pair = ? AND rules_hash = ? "
        "ORDER BY day DESC LIMIT 1", (rule, pair, rules_hash)).fetchone()
    return (date.fromisoformat(row[0]), row[1]) if row else None


def _save(conn: sqlite3.Connection, day: date, rule: str, pair: str, state: str,
          detail: dict[str, Any], rules_hash: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO slow_signals(day, rule, pair, state, detail_json, rules_hash) "
        "VALUES (?,?,?,?,?,?)",
        (day.isoformat(), rule, pair, state, json.dumps(detail, ensure_ascii=False), rules_hash))


def evaluate(conn: sqlite3.Connection, cfg: SlowConfig, pair: Pair) -> PairResult:
    """저장된 가격으로 한 종목 짝을 점검하고 기록한다.

    마지막으로 기록한 날 뒤의 모든 거래일을 차례로 계산한다. 며칠 꺼 두었어도 그 사이에
    바뀐 날이 빠지지 않는다. 처음 돌릴 때는 가장 최근 날 하나만 기록한다.
    """
    out = PairResult(pair)
    signal = prices.load(conn, pair.signal)
    fear = prices.load(conn, cfg.fear_index)
    if not len(signal):
        out.notes.append(f"{pair.signal} 의 가격이 없어요")
        return out
    h = cfg.rules_hash(pair)
    last = _last_state(conn, TREND, pair.name, h)
    out.first_run = last is None
    todo = [d for d in signal.days if last is None or d > last[0]]
    if last is None:
        todo = todo[-1:]
    previous = last[1] if last else None
    need = cfg.panic.lookback_days + cfg.panic.history_days + 1
    for day in todo:
        closes = signal.upto(day).closes
        t = rules.trend(closes[-cfg.trend.sma_days:], cfg.trend)
        if t is not None:
            _save(conn, day, TREND, pair.name, t.state, asdict(t), h)
            if previous is not None and t.state != previous:
                out.trend_changed.append((day, t.state))
            previous = t.state
    # 공포 주간은 추세와 따로 센다. 공포 지수가 없는 날은 기록하지 않고 다음 점검 때 다시
    # 계산한다 ('신호 없음'으로 적어 버리면 그날의 신호를 영영 놓친다).
    for day in _panic_todo(conn, pair.name, h, signal.days):
        vix = fear.value_on(day)
        if vix is None:
            continue
        p = rules.panic_week(signal.upto(day).closes[-need:], vix, cfg.panic)
        if p is not None:
            _save(conn, day, PANIC, pair.name, p.state, asdict(p), h)
            if p.signal:
                out.panic_days.append(day)
    conn.commit()
    out.day = signal.days[-1]
    closes = signal.closes
    out.trend = rules.trend(closes[-cfg.trend.sma_days:], cfg.trend)
    out.panic = rules.panic_week(closes[-need:], fear.value_on(out.day), cfg.panic)
    if out.trend is None:
        out.notes.append(f"{pair.signal} 의 기록이 {cfg.trend.sma_days}거래일보다 적어서 "
                         "추세를 판단할 수 없어요")
    if out.panic is not None and out.panic.vix is None:
        out.notes.append("그날의 공포 지수가 아직 없어요. 공포 주간은 판단하지 않았고, 다음 "
                         "점검 때 그날 것부터 다시 계산합니다")
    return out


def _panic_todo(conn: sqlite3.Connection, pair: str, rules_hash: str,
                days: tuple[date, ...]) -> list[date]:
    """공포 주간을 아직 기록하지 않은 거래일. 처음이면 가장 최근 날 하나."""
    first = conn.execute("SELECT MIN(day) FROM slow_signals WHERE pair = ? AND rules_hash = ?",
                         (pair, rules_hash)).fetchone()[0]
    if first is None:
        return list(days[-1:])
    done = {r[0] for r in conn.execute(
        "SELECT day FROM slow_signals WHERE rule = ? AND pair = ? AND rules_hash = ?",
        (PANIC, pair, rules_hash))}
    return [d for d in days if d.isoformat() >= first and d.isoformat() not in done]


def check(conn: sqlite3.Connection, cfg: SlowConfig, source: prices.PriceSource,
          now: datetime) -> CheckResult:
    failed = prices.refresh(conn, source, cfg.symbols(), now)
    # 판단에 꼭 필요한 것은 판단용 종목과 공포 지수다. 이것을 못 받았으면 판단하지 않는다.
    needed = {pair.signal for pair in cfg.pairs} | {cfg.fear_index}
    if any(s in failed for s in needed):
        return CheckResult(ok=False, failed=failed)
    result = CheckResult(ok=True, failed=failed,
                         pairs=[evaluate(conn, cfg, pair) for pair in cfg.pairs])
    expected = calendar.last_finished_day(now, cfg.calendar)
    for r in result.pairs:
        if expected and r.day and r.day < expected:
            result.incomplete = True
            r.notes.append(f"{expected} 의 종가가 아직 들어오지 않았어요 (받은 마지막 날은 "
                           f"{r.day}). 조금 뒤에 다시 점검해 주세요")
        if r.panic is not None and r.panic.vix is None:
            result.incomplete = True
    return result


# ---- 한국어 문장 ---------------------------------------------------------------
def _pct(x: float) -> str:
    return f"{abs(x) * 100:.1f}%"


def sentences(result: CheckResult, cfg: SlowConfig) -> list[str]:
    """점검 결과를 사람이 읽는 문장으로."""
    if not result.ok:
        names = ", ".join(sorted(result.failed))
        return [f"[확인 필요] 오늘은 가격을 받지 못해 점검하지 못했어요 ({names}). "
                "전날 값으로 대신 판단하지 않습니다."]
    lines: list[str] = []
    for r in result.pairs:
        head = f"{r.pair.name} · {r.day} 종가 기준" if r.day else r.pair.name
        lines.append(head)
        if r.trend is not None:
            where = "위" if r.trend.gap > 0 else "아래"
            basis = (f"{r.pair.signal} 종가 {r.trend.close:,.2f}, {cfg.trend.sma_days}일 평균 "
                     f"{r.trend.average:,.2f}보다 {_pct(r.trend.gap)} {where}")
            state = STATE_TEXT[r.trend.state]
            if r.trend_changed:
                day, new = r.trend_changed[-1]
                act = (f"{r.pair.hold} 를 사는 것" if new == rules.HOLD
                       else f"{r.pair.hold} 를 파는 것")
                lines.append(f"  추세: {day} 에 '{STATE_TEXT[new]}'로 바뀌었어요 ({basis}). "
                             f"규칙은 다음 거래일에 {act}입니다.")
                if len(r.trend_changed) > 1:
                    lines.append(f"    (꺼져 있던 사이에 {len(r.trend_changed)}번 바뀌었어요. "
                                 "마지막 상태만 따르면 됩니다.)")
            elif r.first_run:
                lines.append(f"  추세: 지금은 '{state}'예요 ({basis}). 처음 점검이라 바뀐 것인지는 "
                             "알 수 없어요.")
            else:
                lines.append(f"  추세: '{state}' 그대로예요 ({basis}). 할 일은 없어요.")
        if r.panic is not None:
            vix = "받지 못함" if r.panic.vix is None else f"{r.panic.vix:.1f}"
            basis = (f"최근 {cfg.panic.lookback_days}거래일 {r.panic.week_return * 100:+.1f}%, "
                     f"기준 {r.panic.cutoff * 100:+.1f}% 이하 · 공포 지수 {vix}, "
                     f"기준 {cfg.panic.vix_min:.0f} 이상")
            if r.panic_days:
                lines.append(f"  공포 주간: {r.panic_days[-1]} 에 신호가 났어요 ({basis}). 규칙은 "
                             f"다음 거래일에 {r.pair.panic_symbol} 를 사서 "
                             f"{cfg.panic.hold_days}거래일 뒤에 파는 것입니다.")
            else:
                lines.append(f"  공포 주간: 신호 없음 ({basis}).")
        lines.extend(f"  참고: {note}" for note in r.notes)
    if result.failed:
        lines.append(f"참고: {', '.join(sorted(result.failed))} 의 가격은 받지 못했어요 "
                     "(판단에는 쓰이지 않습니다).")
    if cfg.extra_pairs:
        lines.append(f"참고: config/slow.yaml 의 짝 가운데 첫 번째만 점검해요 "
                     f"({', '.join(cfg.extra_pairs)} 는 쓰지 않습니다).")
    lines.append("이 프로그램은 알려 주기만 합니다. 주문은 직접 넣는 것이고, "
                 "넣을지도 직접 정합니다.")
    return lines
