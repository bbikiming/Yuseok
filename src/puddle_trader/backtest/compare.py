"""실시간 감시가 낸 신호와, 같은 날의 확정된 1분봉으로 다시 계산한 신호를 대조한다.

백테스트가 통과시킨 규칙과 실시간이 실제로 한 일이 같은지 확인하는 용도다. 어긋나면
(1) 실시간이 확정되지 않은 봉을 봤거나 (2) 과거 분봉이 실시간과 다른 기준이거나
(3) 실시간이 신호를 놓쳤다(프로그램이 꺼져 있었음, 후보 압축에서 빠짐)는 뜻이다.
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

from ..bars import Bar
from ..costs import CostModel
from ..db import repository as repo
from ..strategy.detector import DetectorParams
from . import engine


def _day_bars(conn: sqlite3.Connection, sid: str, day: date) -> list[Bar]:
    rows = repo.fetch_candles(conn, sid, "1m", day.isoformat(),
                              (day + timedelta(days=1)).isoformat())
    return [Bar(datetime.fromisoformat(r["timestamp"]), r["open"], r["high"], r["low"],
                r["close"], r["volume"]) for r in rows]


def compare_day(conn: sqlite3.Connection, strategy_cfg: dict[str, Any] | None,
                day: date) -> dict[str, Any]:
    """day 하루의 대조 결과.

    precision: 실시간 신호 가운데 확정된 봉으로도 신호인 비율. 1 에 가까워야 한다.
        낮으면 실시간이 본 봉과 과거 기록이 다르다 (가장 심각한 불일치).
    recall: 확정된 봉으로 계산한 '첫 신호'(보유·쉬는 시간 없이 그날 처음 난 것) 가운데
        실시간도 낸 비율. 낮으면 실시간이 놓치고 있다.
    entry_gap: 일치한 신호에서 (실시간 진입가 − 백테스트 가정 진입가) / 가정 진입가 의 평균.
        양수면 실제가 가정보다 비싸게 산다 → 비용 가정을 올려야 한다.
    """
    det = DetectorParams.from_config(strategy_cfg)
    session = engine.SessionParams.from_config(strategy_cfg)
    live = conn.execute(
        "SELECT symbol_id, detected_at, entry_price, decision, reason FROM signals "
        "WHERE substr(detected_at, 1, 10) = ? ORDER BY detected_at", (day.isoformat(),)).fetchall()
    symbols = {r["symbol_id"] for r in live} | {
        r[0] for r in conn.execute(
            "SELECT DISTINCT symbol_id FROM candles WHERE interval = '1m' "
            "AND substr(timestamp, 1, 10) = ?", (day.isoformat(),))}
    types = {r["id"]: r["security_type"] for r in conn.execute(
        "SELECT id, security_type FROM symbols")}
    one = timedelta(minutes=1)
    backtest: dict[str, dict[datetime, float]] = {}      # 종목 → {신호 봉 시각: 가정 진입가}
    firsts = set()                                       # (종목, 신호 봉 시각): 그날의 첫 신호
    no_bars = []
    for sid in sorted(symbols):
        bars = _day_bars(conn, sid, day)
        if len(bars) < 2:
            no_bars.append(sid)
            continue
        tz = bars[0].ts.tzinfo
        s_open = datetime.combine(day, session.open, tzinfo=tz)
        s_close = datetime.combine(day, session.close, tzinfo=tz)
        entry_from = s_open + timedelta(minutes=session.skip_open_minutes)
        entry_until = s_close - timedelta(minutes=session.skip_close_minutes)
        bars = [b for b in bars if s_open <= b.ts < s_close]
        cost = CostModel.from_config((strategy_cfg or {}).get("costs"), types.get(sid))
        found = {}
        for i, _sig in engine.day_signals(bars, det):
            close_ts = bars[i].ts + one
            if entry_from <= close_ts < entry_until:
                found[bars[i].ts] = cost.buy_fill(bars[i + 1].open)
        backtest[sid] = found
        if found:
            firsts.add((sid, min(found)))
    matched, only_live, gaps = 0, [], []
    live_keys = set()
    for r in live:
        sid = r["symbol_id"]
        bar_ts = datetime.fromisoformat(r["detected_at"]) - one
        live_keys.add((sid, bar_ts))
        if sid not in backtest:
            continue                                     # 그 종목의 분봉이 없어 대조할 수 없다
        assumed = backtest[sid].get(bar_ts)
        if assumed is None:
            only_live.append({"symbol_id": sid, "at": r["detected_at"]})
            continue
        matched += 1
        if r["decision"] == "PAPER_ENTRY" and r["entry_price"]:
            gaps.append(float(r["entry_price"]) / assumed - 1)
    checked = matched + len(only_live)
    missed = sorted(firsts - live_keys)
    return {
        "day": day.isoformat(), "symbols": len(backtest), "no_bars": no_bars,
        "live_signals": len(live), "backtest_signals": sum(len(v) for v in backtest.values()),
        "matched": matched, "only_live": only_live,
        "precision": matched / checked if checked else None,
        "first_signals": len(firsts),
        "missed": [{"symbol_id": sid, "at": (ts + one).isoformat()} for sid, ts in missed],
        "recall": (len(firsts) - len(missed)) / len(firsts) if firsts else None,
        "entry_gap": sum(gaps) / len(gaps) if gaps else None, "entries_compared": len(gaps),
    }
