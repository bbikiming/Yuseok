"""점검 한 번의 전체 순서. 터미널 명령과 화면이 같은 것을 쓴다.

가격 받기 → 규칙 계산·기록 → 할 일 만들기 → 규칙 대조 → 견딜 손실 확인.
알릴 것은 (제목, 본문) 목록으로 돌려준다. 보내는 것은 부르는 쪽이 한다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime

from . import audit, daily, ledger, marks, prices, sizing, track
from .daily import STATE_TEXT, TREND
from .settings import SlowConfig

DRAWDOWN_BLOCK = 0.10      # 내 기록이 고점에서 이만큼 넘게 내려와 있으면 크기를 늘리지 못한다


@dataclass
class Outcome:
    result: daily.CheckResult
    new_tasks: list[ledger.Task] = field(default_factory=list)
    waiting: list[ledger.Task] = field(default_factory=list)     # 전부터 밀려 있던 일
    mismatches: list[audit.Mismatch] = field(default_factory=list)
    notices: list[tuple[str, str]] = field(default_factory=list)  # 보낼 알림 (제목, 본문)
    sized: bool = False


# 표시와 연습/직접은 marks 에 있다. 예전 이름으로도 쓸 수 있게 둔다.
mark_get, mark_set, mode, set_mode = marks.get, marks.put, marks.mode, marks.set_mode


def lost_now(c: sizing.Commitment, f: dict) -> float:
    """내 기록 기준으로 지금까지 잃은 금액 (크기를 바꾸기 전에 잃은 것을 더한다)."""
    return f["carried_loss"] + c.total_amount - f["mine"].value


def drawdown_now(conn: sqlite3.Connection, cfg: SlowConfig, today: date) -> float:
    """내 기록이 고점에서 얼마나 내려와 있는가 (0 또는 음수). 기록이 없으면 0."""
    if not cfg.pairs:
        return 0.0
    f = track.follow(conn, cfg, cfg.pairs[0], sizing.current(conn, today))
    return f["mine"].drawdown if f and f["mine"] else 0.0


def loss_notice(c: sizing.Commitment, lost: float, deepest: float | None) -> tuple[str, str]:
    past = f" 지난 기록에서 이 규칙은 −{deepest:.0%}까지 갔어요." if deepest else ""
    pledge = f' 처음에 적은 약속: "{c.pledge}".' if c.pledge else ""
    return ("[확인 필요] 견딜 손실로 정한 금액에 닿았어요",
            f"내 기록 기준으로 약 {lost:,.0f}원이 줄었어요 (정해 둔 한도 "
            f"{c.max_loss:,.0f}원).{past}{pledge} 이 프로그램은 팔라고 하지 않아요. "
            "처음에 정한 대로 줄일지 멈출지는 직접 정해 주세요.")


def run(conn: sqlite3.Connection, cfg: SlowConfig, source: prices.PriceSource, now: datetime,
        today: date) -> Outcome:
    out = Outcome(daily.check(conn, cfg, source, now))
    if not out.result.ok:
        return out
    c = sizing.current(conn, today)
    out.sized = c is not None
    before = {t.id for t in ledger.tasks(conn, "pending")}
    practice = mode(conn) == "practice"
    for r in out.result.pairs:
        out.new_tasks += ledger.plan(conn, cfg, r, c)
        for m in audit.recheck(conn, cfg, r.pair):
            out.mismatches.append(m)
            if mark_set(conn, f"audit:{m.day}:{m.rule}", f"{m.recorded}->{m.recomputed}"):
                out.notices.append(audit_notice(m))
    fresh = {t.id for t in out.new_tasks}       # 금액이 바뀌어 다시 알리는 일도 여기에 든다
    out.waiting = [t for t in ledger.tasks(conn, "pending")
                   if t.id in before and t.id not in fresh]
    # 공포 주간 신호가 났는데 지난번에 산 것을 팔지 않기로 적어 둔 채라면, 조용히 넘기지 않는다.
    for r in out.result.pairs:
        blocked = [t for t in ledger.declined(conn)
                   if t.sleeve == ledger.PANIC and t.action == ledger.SELL
                   and t.pair == r.pair.name]
        if r.panic_days and blocked and c is not None and c.panic_weight > 0 \
                and mark_set(conn, f"panic_blocked:{r.panic_days[-1]}", today.isoformat()):
            out.notices.append(panic_blocked_notice(r.panic_days[-1], blocked[0]))
    # 해야 하는 날의 종가가 지나도록 하지 않은 일은 한 번만 더 알린다. 그 뒤로는 화면에만 남긴다.
    latest = max((r.day for r in out.result.pairs if r.day), default=None)
    for t in out.waiting:
        if latest and latest >= t.due_day and mark_set(conn, f"remind:{t.id}", today.isoformat()):
            out.notices.append(remind_notice(t, practice))
    for t in out.new_tasks:
        title, body = ledger.notice(t)
        out.notices.append((title.replace("[할 일 있음]", "[연습 · 할 일 있음]") if practice
                            else title, body))
    if c is not None and cfg.pairs:
        f = track.follow(conn, cfg, cfg.pairs[0], c)
        if f and f["mine"] and lost_now(c, f) >= c.max_loss \
                and mark_set(conn, f"loss_limit:{c.id}", today.isoformat()):
            try:
                deepest = sizing.worst_case(conn, cfg, cfg.pairs[0]).trend_drawdown
            except sizing.SizingError:
                deepest = None
            out.notices.append(loss_notice(c, lost_now(c, f), deepest))
    return out


def size_changed(conn: sqlite3.Connection, cfg: SlowConfig, before: sizing.Commitment | None,
                 after: sizing.Commitment, today: date) -> list[str]:
    """크기를 바꾼 직후: 대기 중인 '사세요'의 금액을 맞추고, 사람이 알아야 할 것을 말한다."""
    notes: list[str] = []
    if after.effective_from > today:
        return notes                              # 늘리는 변경은 적용되는 날의 점검에서 맞춘다
    for t in ledger.resize_pending(conn, after):
        notes.append(f"대기 중인 할 일의 금액을 바꿨어요: {ledger.headline(t)}")
    if before is None or not cfg.pairs:
        return notes
    pair = cfg.pairs[0]
    for sleeve, was, now, name in (
            (ledger.TREND, before.trend_amount, after.trend_amount, "추세 주머니"),
            (ledger.PANIC, before.panic_amount, after.panic_amount, "공포 주간 주머니")):
        held = ledger.holding(conn, pair.name, sleeve)
        if held is not None and 0 < now < was - 1:
            notes.append(
                f"{name}에서 들고 있는 {held.symbol} 는 그대로예요. 줄인 만큼"
                f"({ledger.won(was - now)}어치)은 직접 팔아야 내 기록과 맞아요. 이 일은 따로 "
                "알리지 않습니다.")
    return notes


def panic_blocked_notice(day: date, declined: ledger.Task) -> tuple[str, str]:
    return ("[확인 필요] 공포 주간 신호가 났지만 할 일을 만들지 않았어요",
            f"{day} 종가에 신호가 났어요. 그런데 지난번에 산 {declined.symbol} 를 팔지 않기로 "
            "적어 두셔서, 내 기록으로는 아직 들고 있어요. 들고 있는 동안에는 새로 사라고 하지 "
            "않습니다. 이미 파셨으면 화면에서 '다시 할 일로'를 눌러 '했어요'로 적어 주세요. "
            "이 프로그램은 주문을 넣지 않습니다.")


def remind_notice(t: ledger.Task, practice: bool) -> tuple[str, str]:
    tag = "[연습 · 밀린 할 일]" if practice else "[밀린 할 일]"
    return (f"{tag} {ledger.headline(t)}",
            f"{t.due_day} 에 하는 것이 규칙이었는데 아직 '했어요'가 없어요. 늦었지만 규칙은 "
            "그대로예요. 하셨으면 화면에서 '했어요'를, 하지 않기로 했으면 '안 했어요'를 눌러 "
            "주세요. 이 일은 다시 알리지 않고 화면에만 남겨 둡니다. 이 프로그램은 주문을 넣지 "
            "않습니다.")


def audit_notice(m: audit.Mismatch) -> tuple[str, str]:
    what = "추세" if m.rule == TREND else "공포 주간"
    text = {**STATE_TEXT, "signal": "신호", "none": "신호 없음"}
    return ("[확인 필요] 기록해 둔 신호가 다시 계산한 값과 달라요",
            f"{m.day} 의 {what} 신호를 '{text.get(m.recorded, m.recorded)}'로 기록했는데, 지금 "
            f"가격으로 다시 계산하면 '{text.get(m.recomputed, m.recomputed)}'예요. 그날의 가격이 "
            "나중에 고쳐졌을 수 있어요. 그 무렵에 한 일이 있으면 화면에서 확인해 주세요.")


def lines(out: Outcome, cfg: SlowConfig) -> list[str]:
    """터미널에 보여 줄 문장들."""
    text = daily.sentences(out.result, cfg)
    if not out.result.ok:
        return text
    if not out.sized:
        text.append("크기를 아직 정하지 않아서 할 일은 만들지 않았어요. "
                    "`tradebot slow size --total … --max-loss …`")
    for title, body in out.notices:
        text.append(f"{title}\n  {body}")
    for t in out.new_tasks:
        text.append(f"  (끝나면 `tradebot slow done {t.id}`)")
    if out.waiting:
        text.append("밀린 할 일: " + ", ".join(f"{t.id}번 {ledger.headline(t)}"
                                           for t in out.waiting))
    return text
