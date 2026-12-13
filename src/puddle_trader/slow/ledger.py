"""할 일: 규칙의 상태와 지금까지 한 일을 맞춰 보고, 사람이 해야 할 일을 만든다.

프로그램은 주문을 넣지 않는다. 할 일을 만들고, 알리고, 사람이 "했어요"라고 적은 것을 기록한다.
계좌를 읽지 않는 단계이므로 "지금 들고 있는가"는 완료로 표시된 할 일에서 추정한다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

from . import calendar, marks, prices, rules
from .daily import PairResult
from .settings import Pair, SlowConfig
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
    mode: str = marks.PRACTICE      # 이 일이 만들어졌을 때 연습이었는지 직접이었는지
    kind: str = "rule"              # rule = 규칙의 상태 때문에, size = 주머니를 0 으로 정해서


def _task(r: sqlite3.Row) -> Task:
    return Task(r["id"], r["pair"], r["sleeve"], r["action"], r["symbol"], r["amount"],
                date.fromisoformat(r["signal_day"]), date.fromisoformat(r["due_day"]),
                r["reason"], r["status"], bool(r["late"]),
                date.fromisoformat(r["done_day"]) if r["done_day"] else None,
                r["price"], r["qty"], r["note"], r["mode"], r["kind"])


def tasks(conn: sqlite3.Connection, status: str | None = None, limit: int = 50,
          mode: str | None = None) -> list[Task]:
    """할 일 목록 (최근 것부터). mode 를 주면 연습 또는 직접의 것만."""
    where, args = [], []
    for column, value in (("status", status), ("mode", mode)):
        if value:
            where.append(f"{column} = ?")
            args.append(value)
    rows = conn.execute(
        "SELECT * FROM slow_tasks" + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
    return [_task(r) for r in rows]


def _last(conn: sqlite3.Connection, pair: str, sleeve: str, status: str) -> Task | None:
    row = conn.execute(
        "SELECT * FROM slow_tasks WHERE pair = ? AND sleeve = ? AND status = ? AND mode = ? "
        "ORDER BY id DESC LIMIT 1", (pair, sleeve, status, marks.mode(conn))).fetchone()
    return _task(row) if row else None


def holding(conn: sqlite3.Connection, pair: str, sleeve: str) -> Task | None:
    """이 주머니가 지금 들고 있다고 보는가. 마지막으로 '했어요'가 매수면 그 할 일을 돌려준다.

    연습과 직접은 따로 센다. 연습 때 '했어요'로 적은 것은 직접 하는 기록의 보유가 아니다.
    """
    done = _last(conn, pair, sleeve, "done")
    return done if done and done.action == BUY else None


def _add(conn: sqlite3.Connection, pair: str, sleeve: str, action: str, symbol: str,
         amount: float | None, signal_day: date, due_day: date, reason: str,
         late: bool = False, kind: str = "rule") -> Task | None:
    cur = conn.execute(
        "INSERT OR IGNORE INTO slow_tasks(pair, sleeve, action, symbol, amount, signal_day, "
        "due_day, reason, late, mode, kind) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (pair, sleeve, action, symbol, amount, signal_day.isoformat(), due_day.isoformat(),
         reason, int(late), marks.mode(conn), kind))
    if not cur.rowcount:
        # 같은 날 같은 일을 이미 만들었다. 거뒀던 일이면(크기를 0 으로 했다가 되돌림, 연습과
        # 직접을 오감) 되살린다. 사람이 답했거나 버린 일은 다시 만들지 않는다.
        row = conn.execute(
            "SELECT * FROM slow_tasks WHERE pair = ? AND sleeve = ? AND action = ? "
            "AND signal_day = ? AND mode = ?",
            (pair, sleeve, action, signal_day.isoformat(), marks.mode(conn))).fetchone()
        if row is None or row["status"] != "superseded":
            return None
        conn.execute(
            "UPDATE slow_tasks SET status = 'pending', note = '', amount = ?, due_day = ?, "
            "reason = ?, late = ?, kind = ? WHERE id = ?",
            (amount, due_day.isoformat(), reason, int(late), kind, row["id"]))
        return _task(conn.execute("SELECT * FROM slow_tasks WHERE id = ?",
                                  (row["id"],)).fetchone())
    return _task(conn.execute("SELECT * FROM slow_tasks WHERE id = ?",
                              (cur.lastrowid,)).fetchone())


def _close(conn: sqlite3.Connection, task: Task, status: str, note: str) -> None:
    conn.execute("UPDATE slow_tasks SET status = ?, note = ? WHERE id = ?",
                 (status, note, task.id))


def trade_index(task: Task, days: tuple[date, ...]) -> int | None:
    """'했어요'로 적은 일이 어느 거래일의 종가에 이뤄진 것으로 볼지.

    제때 했으면(해야 하는 날 또는 그 다음 날에 적음) 해야 하는 날의 종가. 더 늦게 적었으면
    적은 날의 전 거래일 종가 (미국장은 한국 날짜로 다음 날 아침에 끝난다). 그날의 가격이
    아직 없으면 None (가격이 들어오면 반영된다).
    """
    if task.done_day is None:
        return None
    if task.done_day <= task.due_day + timedelta(days=1):
        return next((i for i, d in enumerate(days) if d >= task.due_day), None)
    before = [i for i, d in enumerate(days) if d < task.done_day]
    return before[-1] if before else None


def declined(conn: sqlite3.Connection) -> list[Task]:
    """'안 했어요'로 적은 채 남아 있는 일 (그 주머니에서 그 뒤에 다른 일이 없는 것)."""
    rows = conn.execute(
        "SELECT * FROM slow_tasks t WHERE status = 'skipped' AND mode = ? AND NOT EXISTS ("
        "SELECT 1 FROM slow_tasks n WHERE n.pair = t.pair AND n.sleeve = t.sleeve "
        "AND n.mode = t.mode AND n.id > t.id) ORDER BY id", (marks.mode(conn),)).fetchall()
    return [_task(r) for r in rows]


def _answered(conn: sqlite3.Connection, pair: str, sleeve: str) -> Task | None:
    """이 주머니에서 사람이 마지막으로 답한 일 ('했어요' 또는 '안 했어요')."""
    row = conn.execute(
        "SELECT * FROM slow_tasks WHERE pair = ? AND sleeve = ? AND mode = ? "
        "AND status IN ('done','skipped') ORDER BY id DESC LIMIT 1",
        (pair, sleeve, marks.mode(conn))).fetchone()
    return _task(row) if row else None


def _declined(conn: sqlite3.Connection, cfg: SlowConfig, pair: Pair, sleeve: str,
              action: str, by_rule: bool = True) -> bool:
    """사람이 '안 했어요'라고 답한 일을 날마다 다시 만들지 않는다.

    추세 규칙 때문에 생긴 일은 규칙의 상태가 한 번 반대로 갔다가 돌아오면 새 신호로 보고
    다시 만든다. 크기를 0 으로 정해서 생긴 일과 공포 주간의 파는 일은 사람이 다시 열 때까지
    그대로 둔다. 규칙 때문에 거절한 일이 크기 때문에 생기는 일을 막지는 않는다 (그 반대도).
    """
    last = _answered(conn, pair.name, sleeve)
    if last is None or last.status != "skipped" or last.action != action:
        return False
    if sleeve != TREND:
        return True
    if not by_rule or last.kind != "rule":
        return not by_rule and last.kind == "size"
    opposite = rules.CASH if action == BUY else rules.HOLD
    flipped = conn.execute(
        "SELECT 1 FROM slow_signals WHERE rule = 'trend' AND pair = ? AND rules_hash = ? "
        "AND day > ? AND state = ? LIMIT 1",
        (pair.name, cfg.rules_hash(pair), last.signal_day.isoformat(), opposite)).fetchone()
    return flipped is None


def plan(conn: sqlite3.Connection, cfg: SlowConfig, result: PairResult,
         commitment: Commitment | None) -> list[Task]:
    """점검 결과로 새로 생긴 할 일을 만든다. 크기를 정하지 않았으면 만들지 않는다.

    사는 일은 그 주머니의 비중이 0보다 클 때만 만든다. 파는 일은 들고 있으면 비중과
    상관없이 만든다 (비중을 0으로 줄인 뒤에도 들고 있는 것을 잊지 않게).
    """
    if commitment is None or result.day is None:
        return []
    pair, day = result.pair, result.day
    due = calendar.next_market_day(day, cfg.calendar)
    new: list[Task] = resize_pending(conn, commitment)     # 크기를 바꿨으면 금액부터 맞춘다

    # ---- 추세 주머니: 규칙의 상태와 내가 한 일을 맞춘다 ---------------------------
    if result.trend is not None:
        on = commitment.trend_weight > 0
        rule_hold = result.trend.state == rules.HOLD
        want_hold = rule_hold and on
        held = holding(conn, pair.name, TREND)
        pending = _last(conn, pair.name, TREND, "pending")
        if pending and (pending.action == BUY) != want_hold:
            _close(conn, pending, "superseded",
                   "하기 전에 규칙의 상태가 다시 바뀌었어요" if on
                   else "하기 전에 추세 주머니의 크기를 0으로 정했어요")
            pending = None
        if pending is None:
            fresh = bool(result.trend_changed)
            changed = result.trend_changed[-1][0] if fresh else day
            if want_hold and held is None and not _declined(conn, cfg, pair, TREND, BUY):
                why = ("추세 신호가 '들고 있기'로 바뀌었어요" if fresh
                       else "규칙은 지금 '들고 있기'예요 (아직 사지 않았어요)")
                t = _add(conn, pair.name, TREND, BUY, pair.hold, commitment.trend_amount,
                         changed, due, why, late=changed < day)
                new += [t] if t else []
            elif not want_hold and held is not None \
                    and not _declined(conn, cfg, pair, TREND, SELL, by_rule=not rule_hold):
                if rule_hold:
                    why, changed = "추세 주머니의 크기를 0으로 정했어요 (아직 들고 있어요)", day
                elif fresh:
                    why = "추세 신호가 '현금으로 있기'로 바뀌었어요"
                else:
                    why = "규칙은 지금 '현금으로 있기'예요 (아직 팔지 않았어요)"
                t = _add(conn, pair.name, TREND, SELL, held.symbol, None, changed, due, why,
                         late=changed < day, kind="size" if rule_hold else "rule")
                new += [t] if t else []

    # ---- 공포 주간 주머니 -----------------------------------------------------
    signal = prices.load(conn, pair.signal)
    index = {d: i for i, d in enumerate(signal.days)}
    today_i = index.get(day)
    pending = _last(conn, pair.name, PANIC, "pending")
    if pending and pending.action == BUY and today_i is not None:
        waited = today_i - index.get(pending.signal_day, today_i)
        if commitment.panic_weight <= 0:
            _close(conn, pending, "superseded", "하기 전에 공포 주간 주머니를 껐어요")
            pending = None
        elif waited > PANIC_BUY_GRACE_DAYS:
            _close(conn, pending, "expired",
                   "사흘 넘게 지나서 버렸어요 (한 주의 절반이 지났어요)")
            pending = None
    held = holding(conn, pair.name, PANIC)
    if commitment.panic_weight > 0 and result.panic_days and held is None and pending is None:
        sig = result.panic_days[-1]
        waited = (today_i - index[sig]) if today_i is not None and sig in index else 0
        if waited <= PANIC_BUY_GRACE_DAYS:
            why = f"공포 주간 신호가 났어요. {cfg.panic.hold_days}거래일 뒤에 팝니다"
            t = _add(conn, pair.name, PANIC, BUY, pair.panic_symbol,
                     commitment.panic_amount, sig, due, why, late=waited > 0)
            new += [t] if t else []
    if held is not None and pending is None and today_i is not None \
            and not _declined(conn, cfg, pair, PANIC, SELL):
        bought = trade_index(held, signal.days)       # 산 것으로 보는 거래일 (아직 없으면 None)
        passed = today_i - bought if bought is not None else -1
        if passed >= cfg.panic.hold_days - 1:
            why = f"공포 주간에 산 지 {cfg.panic.hold_days}거래일이 돼요. 규칙은 파는 것입니다"
            t = _add(conn, pair.name, PANIC, SELL, held.symbol, None, day, due, why,
                     late=passed >= cfg.panic.hold_days)
            new += [t] if t else []
    conn.commit()
    return new


def resize_pending(conn: sqlite3.Connection, commitment: Commitment) -> list[Task]:
    """대기 중인 '사세요'의 금액을 지금의 크기에 맞춘다. 바뀐 일을 돌려준다.

    크기를 줄였는데 예전 금액으로 사라고 남아 있으면 안 된다. 0 으로 줄인 것은 여기서
    다루지 않는다 (plan 이 그 일을 거둔다).
    """
    changed: list[Task] = []
    for t in tasks(conn, "pending", mode=marks.mode(conn)):
        target = commitment.trend_amount if t.sleeve == TREND else commitment.panic_amount
        if t.action != BUY or target <= 0 or t.amount is None or abs(t.amount - target) < 1:
            continue
        conn.execute("UPDATE slow_tasks SET amount = ?, note = ? WHERE id = ?",
                     (target, f"크기를 바꿔서 금액이 달라졌어요 (전에는 {won(t.amount)})", t.id))
        changed.append(_task(conn.execute("SELECT * FROM slow_tasks WHERE id = ?",
                                          (t.id,)).fetchone()))
    conn.commit()
    return changed


def reopen(conn: sqlite3.Connection, cfg: SlowConfig, task_id: int) -> Task:
    """'안 했어요'로 적은 일을 다시 할 일로 되돌린다.

    그 주머니의 가장 마지막 일이고, 규칙이 아직 그 일을 하라고 할 때만 된다.
    """
    row = conn.execute("SELECT * FROM slow_tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise ValueError(f"{task_id}번 할 일이 없어요")
    task = _task(row)
    if task.status != "skipped":
        raise ValueError(f"{task_id}번은 '안 했어요'로 적은 일이 아니에요 ({task.status})")
    if task.mode != marks.mode(conn):
        raise ValueError("연습과 직접을 바꾸기 전의 일이라 다시 열 수 없어요")
    newer = conn.execute(
        "SELECT 1 FROM slow_tasks WHERE pair = ? AND sleeve = ? AND mode = ? AND id > ?",
        (task.pair, task.sleeve, task.mode, task.id)).fetchone()
    if newer:
        raise ValueError("그 뒤에 같은 주머니의 다른 일이 있어서 다시 열 수 없어요")
    pair = next((p for p in cfg.pairs if p.name == task.pair), None)
    if pair is None:
        raise ValueError(f"설정에 '{task.pair}' 짝이 없어요")
    if task.sleeve == TREND:
        state = conn.execute(
            "SELECT state FROM slow_signals WHERE rule = 'trend' AND pair = ? AND rules_hash = ? "
            "ORDER BY day DESC LIMIT 1", (pair.name, cfg.rules_hash(pair))).fetchone()
        if task.action == BUY and (state is None or state[0] != rules.HOLD):
            raise ValueError("규칙이 지금은 '현금으로 있기'라서 이 일은 필요 없어요")
    elif task.action == BUY:
        days = prices.load(conn, pair.signal).days
        waited = sum(1 for d in days if d > task.signal_day)
        if waited > PANIC_BUY_GRACE_DAYS:
            raise ValueError("신호가 난 지 사흘이 넘어서 다시 열 수 없어요 (규칙에서 벗어나요)")
    conn.execute("UPDATE slow_tasks SET status = 'pending', late = 1, note = '' WHERE id = ?",
                 (task.id,))
    conn.commit()
    return _task(conn.execute("SELECT * FROM slow_tasks WHERE id = ?", (task.id,)).fetchone())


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
    if task.note.startswith("크기를 바꿔서"):
        late += f" {task.note}."
    body = (f"{task.reason}. {task.signal_day} 종가 기준이고, 다음 거래일({task.due_day})에 하는 "
            f"것이 규칙이에요.{late} 주문은 토스 앱에서 직접 넣어 주세요. 이 프로그램은 주문을 "
            "넣지 않습니다.")
    return f"[할 일 있음] {headline(task)}", body
