"""점검 한 번의 전체 순서. 터미널 명령과 화면이 같은 것을 쓴다.

가격 받기 → 규칙 계산·기록 → 할 일 만들기 → 규칙 대조 → 견딜 손실 확인.
알릴 것은 (제목, 본문) 목록으로 돌려준다. 보내는 것은 부르는 쪽이 한다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime

from . import audit, daily, ledger, prices, sizing, track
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


# ---- 한 번만 해야 하는 일의 표시 --------------------------------------------------
def mark_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM slow_marks WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def mark_set(conn: sqlite3.Connection, key: str, value: str = "") -> bool:
    """처음 적는 것이면 True. 이미 있으면 값만 바꾸고 False."""
    first = mark_get(conn, key) is None
    conn.execute("INSERT INTO slow_marks(key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    conn.commit()
    return first


def mode(conn: sqlite3.Connection) -> str:
    """practice(연습으로 따라가기) 또는 real(직접 주문하며 따라가기). 기본은 연습."""
    return "real" if mark_get(conn, "mode") == "real" else "practice"


def drawdown_now(conn: sqlite3.Connection, cfg: SlowConfig, today: date) -> float:
    """내 기록이 고점에서 얼마나 내려와 있는가 (0 또는 음수). 기록이 없으면 0."""
    if not cfg.pairs:
        return 0.0
    f = track.follow(conn, cfg, cfg.pairs[0], sizing.current(conn, today))
    return f["mine"].drawdown if f and f["mine"] else 0.0


def loss_notice(c: sizing.Commitment, value: float, deepest: float | None) -> tuple[str, str]:
    lost = c.total_amount - value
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
    out.waiting = [t for t in ledger.tasks(conn, "pending") if t.id in before]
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
        if f and f["mine"] and f["mine"].value <= c.total_amount - c.max_loss \
                and mark_set(conn, f"loss_limit:{c.id}", today.isoformat()):
            try:
                deepest = sizing.worst_case(conn, cfg, cfg.pairs[0]).trend_drawdown
            except sizing.SizingError:
                deepest = None
            out.notices.append(loss_notice(c, f["mine"].value, deepest))
    return out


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
