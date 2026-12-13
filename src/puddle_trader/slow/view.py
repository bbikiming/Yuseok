"""화면에 보여줄 내용을 모은다 ("천천히" 화면). 저장된 것만 읽는다 (가격을 받으러 나가지 않는다)."""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from typing import Any

from . import audit, history, ledger, prices, runner, sizing, track
from .daily import PANIC, STATE_TEXT, TREND
from .settings import Pair, SlowConfig

_cache: dict[tuple, dict[str, Any]] = {}      # 지난 기록 계산은 무겁다. 가격이 바뀔 때만 다시 한다


def _past(conn: sqlite3.Connection, cfg: SlowConfig, pair: Pair) -> dict[str, Any] | None:
    """지난 성적표와 가장 나빴던 경우. 가격이 없으면 None."""
    last = conn.execute("SELECT MAX(day), COUNT(*) FROM slow_prices WHERE symbol = ?",
                        (pair.signal,)).fetchone()
    if not last or not last[0]:
        return None
    key = (pair, last[0], last[1], cfg.rules_hash(pair), cfg.switch_cost, cfg.expense)
    if key not in _cache:
        _cache.clear()
        try:
            worst = sizing.worst_case(conn, cfg, pair)
        except sizing.SizingError:
            return None
        signal, hold = prices.load(conn, pair.signal), prices.load(conn, pair.hold)
        rate = prices.load(conn, cfg.rate_index)
        trend = history.trend_history(pair, signal, hold, cfg, rate if len(rate) else None)
        panic = history.panic_history(pair, signal, prices.load(conn, pair.panic_symbol),
                                      prices.load(conn, cfg.fear_index), cfg)
        periods = [{
            "label": p["label"], "start": p["rule"].start.isoformat(),
            "end": p["rule"].end.isoformat(), "cagr": p["rule"].cagr,
            "max_drawdown": p["rule"].max_drawdown, "worst_year": p["rule"].worst_year,
            "worst_year_return": p["rule"].worst_year_return,
            "switches_per_year": p["switches_per_year"], "time_in_market": p["time_in_market"],
            "hold_cagr": p["hold_always"].cagr, "hold_drawdown": p["hold_always"].max_drawdown,
            "index_cagr": p["index"].cagr, "index_drawdown": p["index"].max_drawdown,
        } for p in trend["periods"]]
        _cache[key] = {
            "worst": {"trend_drawdown": worst.trend_drawdown, "panic_trade": worst.panic_trade,
                      "since": worst.since.isoformat() if worst.since else None,
                      "synthetic": worst.synthetic},
            "worst_obj": worst,
            "periods": periods,
            "real_from": trend["real_from"].isoformat() if trend["real_from"] else None,
            "panic": {k: panic[k] for k in ("n", "mean", "win_rate", "worst", "per_year",
                                            "anyday_mean")},
        }
    return _cache[key]


def _commitment(c: sizing.Commitment | None, worst: sizing.Worst | None) -> dict[str, Any] | None:
    if c is None:
        return None
    out = {"total": c.total_amount, "max_loss": c.max_loss, "trend_weight": c.trend_weight,
           "panic_weight": c.panic_weight, "trend_amount": c.trend_amount,
           "panic_amount": c.panic_amount, "pledge": c.pledge,
           "from": c.effective_from.isoformat()}
    if worst is not None:
        out["worst_loss"] = sizing.worst_loss(c.total_amount, c.trend_weight, c.panic_weight,
                                              worst)
    return out


def _task(t: ledger.Task) -> dict[str, Any]:
    return {"id": t.id, "sleeve": t.sleeve, "action": t.action, "symbol": t.symbol,
            "amount": t.amount, "signal_day": t.signal_day.isoformat(), "mode": t.mode,
            "due_day": t.due_day.isoformat(), "reason": t.reason, "status": t.status,
            "late": t.late, "headline": ledger.headline(t),
            "done_day": t.done_day.isoformat() if t.done_day else None, "note": t.note}


PRACTICE_DAYS = 63       # 연습으로 따라가기: 약 3개월(거래일) 또는
PRACTICE_TASKS = 2       # 할 일 2번을 해 보면 과정을 확인한 것으로 본다


def _follow(f: dict[str, Any] | None, c: sizing.Commitment | None) -> dict[str, Any] | None:
    if not f or c is None:
        return None

    def side(s: track.Summary) -> dict[str, float]:
        return {"value": s.value, "change": s.change, "drawdown": s.drawdown}

    mine, lost = f["mine"], runner.lost_now(c, f)
    return {"since": f["since"].isoformat(), "days": f["days"], "rule": side(f["rule"]),
            "mine": side(mine), "monthly": f["monthly"][-12:],
            "lost": lost, "limit": c.max_loss, "at_limit": lost >= c.max_loss,
            "carried_loss": f["carried_loss"], "carried": f["carried_drawdown"] < 0,
            "in_drawdown": mine.drawdown < -runner.DRAWDOWN_BLOCK}


def _steps(checked: bool, sized: bool, read: bool, practised: bool, mode: str, days: int,
           done: int) -> list[dict[str, Any]]:
    """천천히의 다섯 단계. 5단계는 '끝'이 없다. 프로그램이 넘겨 주지도 않는다."""
    real = mode == "real"
    items = [
        ("가격 받아 점검하기", checked, "지금 점검하기를 한 번 누르면 돼요"),
        ("크기 정하기", sized, "얼마를 쓰고 얼마까지 잃어도 되는지 적어요"),
        ("지난 성적표 읽기", read, "가장 깊은 하락과 가장 나빴던 해를 읽고 '읽었어요'를 눌러요"),
        ("연습으로 따라가기", practised or real,
         f"실제 돈 없이 알림과 '했어요'를 해 봐요 ({days}거래일째, 한 일 {done}번 · "
         f"{PRACTICE_DAYS}거래일 또는 {PRACTICE_TASKS}번이면 충분해요)"),
        ("직접 주문하며 따라가기", False,
         "주문은 토스 앱에서 직접 넣어요. 이 프로그램은 넘겨 주지 않고, 직접 정해서 바꿉니다"),
    ]
    out, open_found = [], False
    for n, (title, ok, detail) in enumerate(items, start=1):
        if n == 5:           # 앞의 넷을 마쳤거나 직접 하고 있다고 적었으면 '지금 여기'
            status = "current" if real or not open_found else "locked"
        elif ok:
            status = "done"
        elif not open_found:
            status, open_found = "current", True
        else:
            status = "locked"
        out.append({"n": n, "title": title, "status": status, "detail": detail})
    return out


def overview(conn: sqlite3.Connection, cfg: SlowConfig, today: date) -> dict[str, Any]:
    pairs = []
    worst_obj = None
    for pair in cfg.pairs:
        past = _past(conn, cfg, pair)
        if past and worst_obj is None:
            worst_obj = past["worst_obj"]
        item: dict[str, Any] = {
            "name": pair.name, "signal": pair.signal, "hold": pair.hold,
            "leverage": pair.leverage, "panic_symbol": pair.panic_symbol,
            "day": None, "trend": None, "panic": None,
            "holding": {"trend": ledger.holding(conn, pair.name, ledger.TREND) is not None,
                        "panic": ledger.holding(conn, pair.name, ledger.PANIC) is not None},
            "past": {k: v for k, v in past.items() if k != "worst_obj"} if past else None,
        }
        for rule, key in ((TREND, "trend"), (PANIC, "panic")):
            row = conn.execute(
                "SELECT day, state, detail_json FROM slow_signals WHERE rule = ? AND pair = ? "
                "AND rules_hash = ? ORDER BY day DESC LIMIT 1",
                (rule, pair.name, cfg.rules_hash(pair))).fetchone()
            if row:
                detail = json.loads(row["detail_json"])
                item[key] = dict(detail, state=row["state"], day=row["day"])
                item["day"] = max(item["day"] or "", row["day"])
        if item["trend"]:
            t = item["trend"]
            t["text"] = STATE_TEXT[t["state"]]
            t["gap"] = t["close"] / t["average"] - 1
        pairs.append(item)
    now_mode = runner.mode(conn)
    pending = [_task(t) for t in reversed(ledger.tasks(conn, "pending", mode=now_mode))]
    latest = max((p["day"] for p in pairs if p["day"]), default="")
    for t in pending:                    # 해야 하는 날의 종가가 이미 지났는가
        t["overdue"] = bool(latest) and latest >= t["due_day"]
    recent = [_task(t) for t in ledger.tasks(conn, limit=12) if t.status != "pending"]
    # '안 했어요'로 적어서 다시 알리지 않고 있는 일 (주머니의 마지막 일일 때만 되돌릴 수 있다)
    declined = [_task(t) for t in ledger.declined(conn)]
    current = sizing.current(conn, today)
    follow = track.follow(conn, cfg, cfg.pairs[0], current) if cfg.pairs else None
    done_count = sum(1 for t in ledger.tasks(conn, "done", limit=1000, mode=now_mode)
                     if current and t.done_day and t.done_day >= current.effective_from)
    mismatches = [{"day": m.day.isoformat(), "rule": m.rule, "recorded": m.recorded,
                   "recomputed": m.recomputed}
                  for pair in cfg.pairs for m in audit.recheck(conn, cfg, pair)]
    read = runner.mark_get(conn, "read_history")
    checked = any(p["trend"] for p in pairs)
    practised = bool(follow) and (follow["days"] >= PRACTICE_DAYS or done_count >= PRACTICE_TASKS)
    return {
        "pairs": pairs,
        "follow": _follow(follow, current),
        "mode": now_mode, "mismatches": mismatches,
        "steps": _steps(checked, current is not None, bool(read), practised, now_mode,
                        follow["days"] if follow else 0, done_count),
        "commitment": _commitment(current, worst_obj),
        "waiting": _commitment(sizing.waiting(conn, today), worst_obj),
        "tasks": pending, "recent": recent, "declined": declined,
        "extra_pairs": list(cfg.extra_pairs),
        "rules": {"sma_days": cfg.trend.sma_days, "lookback_days": cfg.panic.lookback_days,
                  "percentile": cfg.panic.percentile, "vix_min": cfg.panic.vix_min,
                  "hold_days": cfg.panic.hold_days, "switch_cost": cfg.switch_cost},
    }
