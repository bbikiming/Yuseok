"""할 일: 규칙의 상태와 지금까지 한 일을 맞춰 보고, 사람이 해야 할 일을 만든다.

프로그램은 주문을 넣지 않는다. 할 일을 만들고, 알리고, 사람이 "했어요"라고 적은 것을 기록한다.
계좌를 읽지 않는 단계이므로 "지금 들고 있는가"는 완료로 표시된 할 일에서 추정한다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date

from ..config import next_weekday
from . import prices, rules
from .daily import PairResult
from .settings import SlowConfig
from .sizing import Commitment

TREND, PANIC = "trend", "panic"
BUY, SELL = "buy", "sell"
PANIC_BUY_GRACE_DAYS = 3       # 공포 주간 매수는 이 거래일 수가 지나면 버린다 (한 주의 절반)


@dataclass(frozen=True)
class Task:
    id: int
    pair: str
    sleeve: str
    action: str
    symbol: str
    amount: float | None
    signal_day: date
    due_day: date
    reason: str
    status: str
    late: bool
    done_day: date | None = None
    price: float | None = None
    qty: float | None = None
    note: str = ""


def _task(r: sqlite3.Row) -> Task:
    return Task(r["id"], r["pair"], r["sleeve"], r["action"], r["symbol"], r["amount"],
                date.fromisoformat(r["signal_day"]), date.fromisoformat(r["due_day"]),
                r["reason"], r["status"], bool(r["late"]),
                date.fromisoformat(r["done_day"]) if r["done_day"] else None,
                r["price"], r["qty"], r["note"])


def tasks(conn: sqlite3.Connection, status: str | None = None, limit: int = 50) -> list[Task]:
    if status:
        rows = conn.execute("SELECT * FROM slow_tasks WHERE status = ? ORDER BY id DESC LIMIT ?",
                            (status, limit)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM slow_tasks ORDER BY id DESC LIMIT ?",
                            (limit,)).fetchall()
    return [_task(r) for r in rows]


def _last(conn: sqlite3.Connection, pair: str, sleeve: str, status: str) -> Task | None:
    row = conn.execute(
        "SELECT * FROM slow_tasks WHERE pair = ? AND sleeve = ? AND status = ? "
        "ORDER BY id DESC LIMIT 1", (pair, sleeve, status)).fetchone()
    return _task(row) if row else None


def holding(conn: sqlite3.Connection, pair: str, sleeve: str) -> Task | None:
    """이 주머니가 지금 들고 있다고 보는가. 마지막으로 '했어요'가 매수면 그 할 일을 돌려준다."""
    done = _last(conn, pair, sleeve, "done")
    return done if done and done.action == BUY else None


def _add(conn: sqlite3.Connection, pair: str, sleeve: str, action: str, symbol: str,
         amount: float | None, signal_day: date, due_day: date, reason: str,
         late: bool = False) -> Task | None:
    cur = conn.execute(
        "INSERT OR IGNORE INTO slow_tasks(pair, sleeve, action, symbol, amount, signal_day, "
        "due_day, reason, late) VALUES (?,?,?,?,?,?,?,?,?)",
        (pair, sleeve, action, symbol, amount, signal_day.isoformat(), due_day.isoformat(),
         reason, int(late)))
    if not cur.rowcount:
        return None                      # 같은 날 같은 일을 이미 만들었다
    return _task(conn.execute("SELECT * FROM slow_tasks WHERE id = ?",
                              (cur.lastrowid,)).fetchone())


def _close(conn: sqlite3.Connection, task: Task, status: str, note: str) -> None:
    conn.execute("UPDATE slow_tasks SET status = ?, note = ? WHERE id = ?",
                 (status, note, task.id))


def plan(conn: sqlite3.Connection, cfg: SlowConfig, result: PairResult,
         commitment: Commitment | None) -> list[Task]:
    """점검 결과로 새로 생긴 할 일을 만든다. 크기를 정하지 않았으면 만들지 않는다."""
    if commitment is None or result.day is None:
        return []
    pair, day = result.pair, result.day
    due = next_weekday(day)
    new: list[Task] = []

    # ---- 추세 주머니: 규칙의 상태와 내가 한 일을 맞춘다 ---------------------------
    if result.trend is not None and commitment.trend_weight > 0:
        want_hold = result.trend.state == rules.HOLD
        held = holding(conn, pair.name, TREND)
        pending = _last(conn, pair.name, TREND, "pending")
        if pending and (pending.action == BUY) != want_hold:
            _close(conn, pending, "superseded", "하기 전에 규칙의 상태가 다시 바뀌었어요")
            pending = None
        if pending is None:
            changed = result.trend_changed[-1][0] if result.trend_changed else day
            if want_hold and held is None:
                why = ("추세 신호가 '들고 있기'로 바뀌었어요" if result.trend_changed
                       else "규칙은 지금 '들고 있기'예요 (아직 사지 않았어요)")
                t = _add(conn, pair.name, TREND, BUY, pair.hold, commitment.trend_amount,
                         changed, due, why, late=changed < day)
                new += [t] if t else []
            elif not want_hold and held is not None:
                why = ("추세 신호가 '현금으로 있기'로 바뀌었어요" if result.trend_changed
                       else "규칙은 지금 '현금으로 있기'예요 (아직 팔지 않았어요)")
                t = _add(conn, pair.name, TREND, SELL, pair.hold, None, changed, due, why,
                         late=changed < day)
                new += [t] if t else []

    # ---- 공포 주간 주머니 -----------------------------------------------------
    if commitment.panic_weight > 0:
        signal = prices.load(conn, pair.signal)
        index = {d: i for i, d in enumerate(signal.days)}
        today_i = index.get(day)
        pending = _last(conn, pair.name, PANIC, "pending")
        if pending and pending.action == BUY and today_i is not None:
            waited = today_i - index.get(pending.signal_day, today_i)
            if waited > PANIC_BUY_GRACE_DAYS:
                _close(conn, pending, "expired",
                       "사흘 넘게 지나서 버렸어요 (한 주의 절반이 지났어요)")
                pending = None
        held = holding(conn, pair.name, PANIC)
        if result.panic_days and held is None and pending is None:
            sig = result.panic_days[-1]
            waited = (today_i - index[sig]) if today_i is not None and sig in index else 0
            if waited <= PANIC_BUY_GRACE_DAYS:
                why = f"공포 주간 신호가 났어요. {cfg.panic.hold_days}거래일 뒤에 팝니다"
                t = _add(conn, pair.name, PANIC, BUY, pair.panic_symbol,
                         commitment.panic_amount, sig, due, why, late=waited > 0)
                new += [t] if t else []
        if held is not None and pending is None and today_i is not None:
            bought = held.done_day or held.due_day
            passed = sum(1 for d in signal.days if bought < d <= day)   # 산 날 뒤의 거래일 수
            if passed >= cfg.panic.hold_days - 1:
                why = f"공포 주간에 산 지 {cfg.panic.hold_days}거래일이 돼요. 규칙은 파는 것입니다"
                t = _add(conn, pair.name, PANIC, SELL, held.symbol, None, day, due, why,
                         late=passed >= cfg.panic.hold_days)
                new += [t] if t else []
    conn.commit()
    return new


def mark(conn: sqlite3.Connection, task_id: int, status: str, today: date,
         price: float | None = None, qty: float | None = None, note: str = "") -> Task:
    """사람이 '했어요' 또는 '안 할래요'를 적는다. 대기 중인 일만 바꿀 수 있다."""
    if status not in ("done", "skipped"):
        raise ValueError("done 또는 skipped 만 적을 수 있어요")
    row = conn.execute("SELECT * FROM slow_tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise ValueError(f"{task_id}번 할 일이 없어요")
    if row["status"] != "pending":
        raise ValueError(f"{task_id}번은 이미 끝난 일이에요 ({row['status']})")
    conn.execute(
        "UPDATE slow_tasks SET status = ?, done_day = ?, price = ?, qty = ?, note = ? WHERE id = ?",
        (status, today.isoformat() if status == "done" else None, price, qty, note[:200],
         task_id))
    conn.commit()
    return _task(conn.execute("SELECT * FROM slow_tasks WHERE id = ?", (task_id,)).fetchone())


# ---- 문장 ---------------------------------------------------------------------
def won(amount: float) -> str:
    return f"약 {round(amount / 10000):,}만원" if amount >= 10000 else f"약 {round(amount):,}원"


def headline(task: Task) -> str:
    if task.action == BUY:
        return f"{task.symbol} 를 {won(task.amount or 0)}어치 사세요"
    return f"{task.symbol} 를 모두 파세요"


def notice(task: Task) -> tuple[str, str]:
    """알림의 (제목, 본문). 접속 코드나 키는 넣지 않는다."""
    late = " 정해진 날보다 늦었지만 규칙은 그대로예요." if task.late else ""
    body = (f"{task.reason}. {task.signal_day} 종가 기준이고, 다음 거래일({task.due_day})에 하는 "
            f"것이 규칙이에요.{late} 주문은 토스 앱에서 직접 넣어 주세요. 이 프로그램은 주문을 "
            "넣지 않습니다.")
    return f"[할 일 있음] {headline(task)}", body
