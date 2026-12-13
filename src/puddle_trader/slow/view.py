"""화면에 보여줄 내용을 모은다 ("천천히" 화면). 저장된 것만 읽는다 (가격을 받으러 나가지 않는다)."""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from typing import Any

from . import history, ledger, prices, sizing
from .daily import PANIC, STATE_TEXT, TREND
from .settings import Pair, SlowConfig

_cache: dict[tuple, dict[str, Any]] = {}      # 지난 기록 계산은 무겁다. 가격이 바뀔 때만 다시 한다


def _past(conn: sqlite3.Connection, cfg: SlowConfig, pair: Pair) -> dict[str, Any] | None:
    """지난 성적표와 가장 나빴던 경우. 가격이 없으면 None."""
    last = conn.execute("SELECT MAX(day), COUNT(*) FROM slow_prices WHERE symbol = ?",
                        (pair.signal,)).fetchone()
    if not last or not last[0]:
        return None
    key = (pair, last[0], last[1], cfg.rules_hash(), cfg.switch_cost, cfg.expense)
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
            "amount": t.amount, "signal_day": t.signal_day.isoformat(),
            "due_day": t.due_day.isoformat(), "reason": t.reason, "status": t.status,
            "late": t.late, "headline": ledger.headline(t),
            "done_day": t.done_day.isoformat() if t.done_day else None, "note": t.note}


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
                (rule, pair.name, cfg.rules_hash())).fetchone()
            if row:
                detail = json.loads(row["detail_json"])
                item[key] = dict(detail, state=row["state"], day=row["day"])
                item["day"] = max(item["day"] or "", row["day"])
        if item["trend"]:
            t = item["trend"]
            t["text"] = STATE_TEXT[t["state"]]
            t["gap"] = t["close"] / t["average"] - 1
        pairs.append(item)
    pending = [_task(t) for t in reversed(ledger.tasks(conn, "pending"))]
    recent = [_task(t) for t in ledger.tasks(conn, limit=12) if t.status != "pending"]
    return {
        "pairs": pairs,
        "commitment": _commitment(sizing.current(conn, today), worst_obj),
        "waiting": _commitment(sizing.waiting(conn, today), worst_obj),
        "tasks": pending, "recent": recent,
        "rules": {"sma_days": cfg.trend.sma_days, "lookback_days": cfg.panic.lookback_days,
                  "percentile": cfg.panic.percentile, "vix_min": cfg.panic.vix_min,
                  "hold_days": cfg.panic.hold_days, "switch_cost": cfg.switch_cost},
    }
