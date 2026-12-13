"""화면에 보여줄 내용을 만드는 로직 (HTTP 와 무관, 테스트하기 쉽게 분리).

원칙: 퍼센트보다 원 단위 금액, 용어보다 문장. 성과 수치는 실제 기록에서만 계산한다.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

from .. import notify, risk
from ..backtest import engine, metrics, verdict
from ..config import AppConfig, next_weekday, pending_overrides, today_kst
from ..costs import CostModel, ceil_to_tick, floor_to_tick
from ..db import repository as repo

SHADOW_MIN_SIGNALS = 30  # 그림자 기록의 참고 하한을 보여 주기 시작하는 신호 수
SHADOW_MIN_DAYS = 10     # ... 와 거래일 수
NEED_DAYS = 20          # 과거로 시험에 필요한 최소 거래일
NEED_PAPER_TRADES = verdict.PAPER_MIN_TRADES  # 이만큼 쌓여야 연습 매매를 판정한다
REF_PRICE = 100_000.0   # "한 번 거래하면 얼마" 예시의 기준 주가


# ---- 금액 계산 ---------------------------------------------------------------
def order_amount(cfg: AppConfig) -> float:
    return float(cfg.risk.get("capital", {}).get("max_order_amount_krw", 300_000))


def quantity(cfg: AppConfig, entry_price: float) -> int:
    """예시 금액 계산용 수량 (최소 1주). 실제 연습 매수는 스캐너가 정한 수량을 기록해 두고 쓴다.
    스캐너는 한 주가 1회 금액보다 비싸면 사지 않는다."""
    return max(1, int(order_amount(cfg) // entry_price)) if entry_price > 0 else 0


def amounts(cost: CostModel, entry: float, exit_: float, qty: int) -> dict[str, int]:
    """가격 차이 / 수수료 / 거래세 / 합계 (원, 반올림)."""
    gross = (exit_ - entry) * qty
    commission = (entry + exit_) * qty * cost.commission_rate
    tax = exit_ * qty * cost.sell_tax_rate
    return {"gross": round(gross), "commission": -round(commission), "tax": -round(tax),
            "net": round(gross - commission - tax)}


def economics(cfg: AppConfig) -> dict[str, Any]:
    """한 번 거래하면 얼마가 오가는지, 10번 중 몇 번 이겨야 본전인지 (주식 / ETF)."""
    ex = cfg.strategy.get("exit", {})
    tp_rate = float(ex.get("take_profit_2_rate", 0.009))
    sl_rate = float(ex.get("stop_loss_rate", -0.005))
    out: dict[str, Any] = {"order_amount": round(order_amount(cfg)), "tp_rate": tp_rate,
                           "sl_rate": sl_rate, "ref_price": round(REF_PRICE), "kinds": {}}
    for kind in ("STOCK", "ETF"):
        cost = CostModel.from_config(cfg.strategy.get("costs"), kind)
        qty = quantity(cfg, REF_PRICE)
        tp = ceil_to_tick(REF_PRICE * (1 + tp_rate), kind)
        sl = floor_to_tick(REF_PRICE * (1 + sl_rate), kind)
        win = amounts(cost, REF_PRICE, tp, qty)["net"]
        loss = amounts(cost, REF_PRICE, cost.sell_fill(sl), qty)["net"]
        flat = amounts(cost, REF_PRICE, REF_PRICE, qty)["net"]
        breakeven = -loss / (win - loss) if win > 0 and loss < 0 else 1.0
        out["kinds"][kind] = {
            "win": win, "loss": loss, "fee_when_flat": -flat,
            "breakeven": breakeven, "need_of_10": min(10, math.ceil(breakeven * 10 - 1e-9)),
            "commission_rate": cost.commission_rate, "sell_tax_rate": cost.sell_tax_rate,
        }
    return out


# ---- 신호를 문장으로 ---------------------------------------------------------
def describe_signal(features: dict[str, float], window_minutes: int) -> list[dict[str, str]]:
    drop = abs(float(features.get("drop_rate", 0.0))) * 100
    held = round(float(features.get("bars_since_trough", 0)))
    vol = float(features.get("volume_ratio", 0.0))
    reasons = [
        {"title": f"{window_minutes}분 사이에 {drop:.1f}% 빠졌어요.",
         "detail": "너무 얕지도, 너무 깊지도 않은 하락이에요."},
        {"title": f"{held}분 동안 더 내려가지 않았어요.",
         "detail": "계속 떨어지는 중이면 사지 않아요."},
    ]
    if vol > 1:
        reasons.append({"title": "사는 사람이 늘면서 올랐어요.",
                        "detail": f"거래가 직전 평균의 {vol:.1f}배로 늘었어요."})
    else:
        reasons.append({"title": "다시 오르기 시작했어요.",
                        "detail": "가격이 바로 앞 1분의 최고가를 넘었어요."})
    return reasons


RESULT_TEXT = {
    "WIN": "목표가에 팔았어요",
    "LOSS": "손절로 팔았어요",
    "TIMEOUT": "시간이 다 돼서 팔았어요",
    "WEAK_WIN": "시간이 다 돼서 팔았어요",
    "INVALID": "결과를 확인하지 못했어요",
}

# ---- 안전 한도 ----------------------------------------------------------------
HALT_TEXT = {
    risk.DAILY_LOSS: "오늘 손실 한도에 닿아서, 오늘은 더 사지 않아요",
    risk.CONSECUTIVE_LOSSES: "연속으로 잃어서, 오늘은 더 사지 않아요",
    risk.API_ERRORS: "증권사 응답이 불안정해서, 잠시 새로 사지 않아요",
}


def halt_notice(reason: str) -> tuple[str, str]:
    """새 진입을 스스로 멈췄을 때의 알림 (제목, 본문)."""
    text = HALT_TEXT.get(reason, "새로 사는 것을 멈췄어요")
    if reason == risk.API_ERRORS:
        return ("[확인 필요] 새로 사는 것을 잠시 멈췄어요",
                f"{text}. 들고 있는 연습 매매는 계속 지켜봅니다. 인터넷 연결을 확인해 주세요.")
    return ("[조치 불필요] 오늘은 더 사지 않아요",
            f"{text}. 들고 있는 연습 매매는 규칙대로 팝니다. 내일 장에 다시 시작해요.")


def recovered_text(counts: dict[str, int]) -> str:
    """꺼져 있던 사이의 연습 매매를 어떻게 정리했는지 한 문장으로."""
    parts = []
    if counts.get("closed"):
        parts.append(f"{counts['closed']}건은 지난 가격 기록으로 결과를 확정했어요")
    if counts.get("resumed"):
        parts.append(f"{counts['resumed']}건은 이어서 지켜봐요")
    if counts.get("invalid"):
        parts.append(f"{counts['invalid']}건은 결과를 확인하지 못했어요")
    if counts.get("pending"):
        parts.append(f"{counts['pending']}건은 다음에 다시 확인해요")
    return ", ".join(parts)


def guard_summary(cfg: AppConfig, usage: dict[str, Any]) -> dict[str, Any]:
    """홈에 보여줄 '오늘 안전 한도': 얼마나 썼는지와, 멈췄다면 그 이유."""
    out = dict(usage)
    out["text"] = HALT_TEXT.get(usage.get("halted") or "", "")
    limits = engine.LimitParams.from_config(cfg.risk, cfg.strategy)
    rate = limits.guard.daily_loss_rate(engine.ExitParams.from_config(cfg.strategy).stop_loss_rate)
    out["loss_limit_krw"] = round(rate * order_amount(cfg)) if rate else None
    return out


# ---- 휴대폰 알림 --------------------------------------------------------------
def entry_notice(cfg: AppConfig, pos: Any, demo: bool = False) -> tuple[str, str]:
    """연습으로 샀을 때 보낼 알림 (제목, 본문). pos 는 스캐너의 Position."""
    name = pos.spec.name or pos.spec.code
    qty = getattr(pos, "qty", None) or quantity(cfg, pos.entry_price)
    return notify.entry_message(name, pos.entry_price, qty, pos.tp, pos.sl, pos.deadline, demo)


def exit_notice(cfg: AppConfig, spec: Any, trade: Any, demo: bool = False) -> tuple[str, str]:
    """연습 매매가 끝났을 때 보낼 알림. 금액은 화면과 같은 방식(수수료·세금 뺀 값)으로 계산한다."""
    cost = CostModel.from_config(cfg.strategy.get("costs"), spec.security_type)
    qty = getattr(trade, "qty", None) or quantity(cfg, trade.entry_price)
    net = amounts(cost, trade.entry_price, trade.exit_price, qty)["net"]
    return notify.exit_message(spec.name or spec.code, trade.result, trade.entry_price,
                               trade.exit_price, qty, net, demo)


def notify_summary(cfg: notify.NotifyConfig, last: dict[str, Any] | None,
                   remote: bool) -> dict[str, Any]:
    """설정 화면에 보여줄 알림 상태. 토큰은 내보내지 않고, 주제 이름은 이 컴퓨터에만 보여준다."""
    return {
        "channel": cfg.channel, "ready": cfg.ready,
        "telegram": {"has_token": bool(cfg.telegram_token), "has_chat": bool(cfg.telegram_chat)},
        "ntfy": {"has_topic": bool(cfg.ntfy_topic), "topic": None if remote else cfg.ntfy_topic,
                 "server": cfg.ntfy_server},
        "on_entry": cfg.on_entry, "on_exit": cfg.on_exit, "last": last,
    }


# ---- DB 조회 -----------------------------------------------------------------
def _symbol_meta(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    return {r["id"]: {"name": r["name"] or r["code"], "security_type": r["security_type"]}
            for r in conn.execute("SELECT id, code, name, security_type FROM symbols")}


def _trade_row(cfg: AppConfig, meta: dict[str, dict[str, Any]], r: sqlite3.Row) -> dict[str, Any]:
    m = meta.get(r["symbol_id"], {"name": r["symbol_id"], "security_type": None})
    cost = CostModel.from_config(cfg.strategy.get("costs"), m["security_type"])
    entry = float(r["entry_price"])
    qty = int(r["qty"]) if r["qty"] else quantity(cfg, entry)   # 옛 기록에는 수량이 없다
    row: dict[str, Any] = {
        "signal_id": r["signal_id"], "symbol_id": r["symbol_id"], "name": m["name"],
        "entry_time": r["entry_time"], "entry_price": entry, "qty": qty,
        "tp": r["tp2_price"], "sl": r["sl_price"],
        "exit_time": r["exit_time"], "exit_price": r["exit_price"], "result": r["result"],
        "open": r["exit_time"] is None,
        # 프로그램이 꺼져 있었고 그때의 가격 기록도 구하지 못해 결과를 알 수 없는 매매
        "invalid": r["exit_time"] is not None and r["exit_price"] is None,
    }
    if r["exit_price"] is not None:
        row["amounts"] = amounts(cost, entry, float(r["exit_price"]), qty)
    if r["exit_time"] is not None:
        row["result_text"] = RESULT_TEXT.get(r["result"], r["result"])
    return row


_TRADE_SQL = (
    "SELECT p.signal_id, s.symbol_id, p.entry_time, p.entry_price, p.tp2_price, p.sl_price, "
    "p.exit_time, p.exit_price, p.result, p.qty "
    "FROM paper_trades p JOIN signals s ON s.id = p.signal_id "
)


def history(conn: sqlite3.Connection, cfg: AppConfig, limit: int = 200) -> dict[str, Any]:
    meta = _symbol_meta(conn)
    rows = conn.execute(_TRADE_SQL + "ORDER BY p.entry_time DESC LIMIT ?", (limit,)).fetchall()
    trades = [_trade_row(cfg, meta, r) for r in rows]
    closed = [t for t in trades if "amounts" in t]
    nets = [t["amounts"]["net"] for t in closed]
    return {
        "trades": trades,
        "summary": {
            "invalid": sum(1 for t in trades if t["invalid"]),
            "closed": len(closed),
            "wins": sum(1 for t in closed if t["result"] == "WIN"),
            "losses": sum(1 for t in closed if t["result"] == "LOSS"),
            "timeouts": sum(1 for t in closed if t["result"] in ("TIMEOUT", "WEAK_WIN")),
            "net_total": sum(nets),
            # 지금까지 수수료·거래세로 나간 돈 (원, 양수). 이기든 지든 나간다.
            "costs_total": -sum(t["amounts"]["commission"] + t["amounts"]["tax"] for t in closed),
        },
    }


def period_totals(conn: sqlite3.Connection, cfg: AppConfig, today: date) -> dict[str, Any]:
    """이번 주(월요일부터)·이번 달에 끝난 연습 매매의 합계와, 지금까지 나간 수수료·세금.

    홈에는 장중에 오르내리는 숫자 대신 이 느린 숫자를 보여준다.
    """
    closed = [t for t in history(conn, cfg, limit=5000)["trades"] if "amounts" in t]
    monday = (today - timedelta(days=today.weekday())).isoformat()
    month = today.isoformat()[:7]

    def total(rows: list[dict[str, Any]]) -> dict[str, int]:
        return {"closed": len(rows), "net": sum(t["amounts"]["net"] for t in rows)}

    return {
        "week": total([t for t in closed if monday <= t["entry_time"][:10] <= today.isoformat()]),
        "month": total([t for t in closed if t["entry_time"][:7] == month]),
        "costs_total": -sum(t["amounts"]["commission"] + t["amounts"]["tax"] for t in closed),
    }


TRACK_MIN = 30   # 같은 규칙의 지난 결과를 "몇 번 중 몇 번"으로 말하려면 필요한 수


def rule_track(conn: sqlite3.Connection, signal_id: str) -> dict[str, Any]:
    """이 매매와 같은 규칙(설정 지문)으로 끝난 연습 매매가 지금까지 어떻게 끝났는가.

    설명이 믿음만 키우지 않게, 이유 옆에 실제 빈도를 함께 보여준다. 모자라면 말하지 않는다.
    """
    row = conn.execute("SELECT config_hash FROM paper_trades WHERE signal_id = ?",
                       (signal_id,)).fetchone()
    if row is None:
        return {"n": 0, "wins": 0, "losses": 0, "enough": False, "need": TRACK_MIN}
    if row["config_hash"] is None:
        where, args = "config_hash IS NULL", ()
    else:
        where, args = "config_hash = ?", (row["config_hash"],)
    rates = [float(r["pnl_rate"]) for r in conn.execute(
        "SELECT pnl_rate FROM paper_trades WHERE exit_time IS NOT NULL AND pnl_rate IS NOT NULL "
        f"AND result != 'INVALID' AND {where}", args)]
    wins = sum(1 for r in rates if r > 0)
    return {"n": len(rates), "wins": wins, "losses": len(rates) - wins,
            "enough": len(rates) >= TRACK_MIN, "need": TRACK_MIN}


def day_summary_notice(conn: sqlite3.Connection, cfg: AppConfig, day: date,
                       demo: bool = False) -> tuple[str, str]:
    """장이 끝났을 때 하루에 한 번 보내는 정리 알림 (제목, 본문)."""
    trades = [t for t in history(conn, cfg, limit=500)["trades"]
              if t["entry_time"][:10] == day.isoformat()]
    closed = [t for t in trades if "amounts" in t]
    head = "[조치 불필요] 오늘 연습 정리" + (" (데모)" if demo else "")
    if not trades:
        return head, "오늘은 조건이 맞는 신호가 없어서 연습 매매를 하지 않았어요."
    net = sum(t["amounts"]["net"] for t in closed)
    wins = sum(1 for t in closed if t["result"] == "WIN")
    losses = sum(1 for t in closed if t["result"] == "LOSS")
    body = (f"연습 매매 {len(closed)}번 (목표가 {wins}번 · 손절 {losses}번 · "
            f"그 밖 {len(closed) - wins - losses}번), 합계 {notify._signed(net)} "
            "(수수료·세금 뺀 뒤).")
    unknown = len(trades) - len(closed)
    if unknown:
        body += f" 결과를 확인하지 못한 매매 {unknown}건."
    return head, body + " 실제 주문은 나가지 않았어요."


def signal_detail(conn: sqlite3.Connection, cfg: AppConfig,
                  signal_id: str) -> dict[str, Any] | None:
    sig = conn.execute(
        "SELECT id, symbol_id, detected_at, entry_price, puddle_score, features_json, spread_rate "
        "FROM signals WHERE id = ?", (signal_id,)).fetchone()
    if sig is None:
        return None
    meta = _symbol_meta(conn)
    trade = conn.execute(_TRADE_SQL + "WHERE p.signal_id = ?", (signal_id,)).fetchone()
    features = json.loads(sig["features_json"] or "{}")
    window = int(cfg.strategy.get("puddle", {}).get("drop_window_minutes", 10))
    bars = conn.execute(
        "SELECT timestamp, close, low, high FROM candles WHERE symbol_id = ? AND interval = '1m' "
        "AND timestamp < ? ORDER BY timestamp DESC LIMIT 30",
        (sig["symbol_id"], sig["detected_at"])).fetchall()
    bars = [{"t": b["timestamp"], "c": b["close"], "l": b["low"], "h": b["high"]}
            for b in reversed(bars)]
    m = meta.get(sig["symbol_id"], {"name": sig["symbol_id"], "security_type": None})
    cost = CostModel.from_config(cfg.strategy.get("costs"), m["security_type"])
    out: dict[str, Any] = {
        "signal_id": sig["id"], "symbol_id": sig["symbol_id"], "name": m["name"],
        "detected_at": sig["detected_at"], "reasons": describe_signal(features, window),
        "bars": bars, "window_minutes": window,
        "max_hold_minutes": int(cfg.strategy.get("exit", {}).get("max_hold_minutes", 15)),
    }
    out["track"] = rule_track(conn, signal_id)
    if trade is not None:
        row = _trade_row(cfg, meta, trade)
        out["trade"] = row
        entry, qty = row["entry_price"], row["qty"]
        out["plan"] = {
            "win": amounts(cost, entry, float(row["tp"]), qty),
            "loss": amounts(cost, entry, cost.sell_fill(float(row["sl"])), qty),
            "flat": amounts(cost, entry, entry, qty),
            "sl_fill": cost.sell_fill(float(row["sl"])),
        }
    return out


def coverage(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = repo.candle_coverage(conn, "1m")
    symbols = [{"symbol_id": r["symbol_id"], "name": r["name"] or r["symbol_id"],
                "days": r["days"], "first": r["first_ts"], "last": r["last_ts"]} for r in rows]
    return {"days": max((s["days"] for s in symbols), default=0), "need": NEED_DAYS,
            "symbols": symbols}


def paper_stats(conn: sqlite3.Connection, cfg: AppConfig) -> dict[str, Any]:
    """연습 매매 기록의 세 갈래 판정: 통과 / 계속 / 중단 (verdict.paper_verdict).

    지금 설정으로 한 거래만 센다. 설정을 바꾸기 전의 거래(other)와 결과를 확인하지 못한
    거래(invalid)는 건수만 따로 알려 준다. 서로 다른 규칙의 성적을 섞으면 판정이 뜻을 잃는다.
    """
    current = engine.config_fingerprint(cfg.strategy, cfg.risk)
    rows = conn.execute(
        "SELECT pnl_rate, result, config_hash, substr(entry_time, 1, 10) AS day "
        "FROM paper_trades WHERE exit_time IS NOT NULL ORDER BY exit_time").fetchall()
    valid = [r for r in rows if r["pnl_rate"] is not None and r["result"] != "INVALID"]
    mine = [r for r in valid if r["config_hash"] == current]
    out = verdict.paper_verdict([float(r["pnl_rate"]) for r in mine], [r["day"] for r in mine])
    out.update(other=len(valid) - len(mine), invalid=len(rows) - len(valid))
    out["text"] = paper_text(out)
    return out


def paper_text(p: dict[str, Any]) -> str:
    """연습 매매 판정을 한 문장으로 (실전까지의 4단계와 연습 기록 화면)."""
    state, k = p.get("state"), p.get("judged_at")
    if state == "pass":
        return f"연습 {k}번에서도 수수료·세금을 빼고 남았어요"
    if state == "stop":
        if k and k >= p["max"]:
            return f"연습 {k}번까지 했지만 남는다고 볼 수 없었어요. 이 규칙은 여기서 멈춰요"
        return f"연습 {k}번을 보니 잃는 쪽이 분명해요. 이 규칙은 여기서 멈춰요"
    if state == "continue":
        if p["judged_days"] < p["need_days"]:
            why = f"거래한 날이 {p['judged_days']}일뿐이에요 ({p['need_days']}일 필요)"
        else:
            why = "아직 운과 구분되지 않아요"
        return f"연습 {k}번까지 봤어요. {why}. 다음 판정은 {p['next_at']}번째"
    return (f"연습 매매 {p.get('n', 0)}번 / {p.get('need', NEED_PAPER_TRADES)}번 필요"
            + (f" (거래한 날 {p['days']}일 / {p['need_days']}일)" if "days" in p else ""))


def shadow_stats(conn: sqlite3.Connection, cfg: AppConfig) -> dict[str, Any]:
    """그림자 추적의 요약: 신호가 날 때마다 여러 목표·손절 조합으로 샀다면 어떻게 끝났을지.

    지금의 '신호를 고르는 규칙'으로 쌓인 기록만 센다. 규칙 자체가 걸러낸 신호(지수 급락,
    유의사항, 넓은 스프레드 등)는 빼고 건수만 알려 준다. 판정에는 쓰지 않는다: 하루 횟수나
    쉬는 시간 같은 제한을 적용하지 않은 가상 기록이고, 1분봉으로 계산한 값이기 때문이다.
    """
    from ..realtime.scanner import RULE_FILTERED

    current = engine.detect_fingerprint(cfg.strategy)
    rows = conn.execute(
        "SELECT signal_id, reason, tp_rate, sl_rate, exit_time, result, pnl_rate, "
        "substr(entry_time, 1, 10) AS day FROM shadow_trades WHERE config_hash = ? "
        "ORDER BY entry_time", (current,)).fetchall()
    ex = engine.ExitParams.from_config(cfg.strategy)
    mine = (round(ex.take_profit_rate, 6), round(ex.stop_loss_rate, 6))
    amount = order_amount(cfg)
    by_variant: dict[tuple[float, float], list[tuple[float, str]]] = {}
    signals, filtered, waiting, days = set(), set(), set(), set()
    for r in rows:
        if r["reason"] in RULE_FILTERED:
            filtered.add(r["signal_id"])
            continue
        if r["exit_time"] is None:
            waiting.add(r["signal_id"])
            continue
        if r["pnl_rate"] is None or r["result"] == "INVALID":
            continue
        signals.add(r["signal_id"])
        days.add(r["day"])
        key = (round(r["tp_rate"], 6), round(r["sl_rate"], 6))
        by_variant.setdefault(key, []).append((float(r["pnl_rate"]), r["day"]))
    variants = []
    for (tp, sl), items in sorted(by_variant.items(), key=lambda kv: (kv[0] != mine, kv[0])):
        nets = [n for n, _ in items]
        wins = sum(1 for n in nets if n > 0)
        # 참고용: 운이 나빴을 때의 한 번 평균 (거래일 단위 신뢰구간 하한).
        # 표본이 적으면 내지 않는다.
        low = None
        if len(nets) >= SHADOW_MIN_SIGNALS and len({d for _, d in items}) >= SHADOW_MIN_DAYS:
            low = round(metrics.bootstrap_mean_ci(nets, groups=[d for _, d in items])[0] * amount)
        variants.append({"tp_rate": tp, "sl_rate": sl, "current": (tp, sl) == mine,
                         "n": len(nets), "wins": wins,
                         "avg_net": round(sum(nets) / len(nets) * amount), "low_net": low})
    return {"signals": len(signals), "days": len(days), "waiting": len(waiting),
            "filtered": len(filtered), "variants": variants,
            "enabled": bool(engine.shadow_variants(cfg.strategy))}


def today_events(conn: sqlite3.Connection, cfg: AppConfig, today: date) -> list[dict[str, str]]:
    meta = _symbol_meta(conn)
    day = today.isoformat()
    rows = conn.execute(_TRADE_SQL + "WHERE substr(p.entry_time, 1, 10) = ? ORDER BY p.entry_time",
                        (day,)).fetchall()
    events: list[dict[str, str]] = []
    for r in rows:
        t = _trade_row(cfg, meta, r)
        events.append({"at": t["entry_time"], "time": t["entry_time"][11:16],
                       "signal_id": t["signal_id"], "text": f"{t['name']} · 연습으로 샀어요"})
        if "amounts" in t:
            net = f"{t['amounts']['net']:+,}".replace("-", "−")
            events.append({"at": t["exit_time"], "time": t["exit_time"][11:16],
                           "signal_id": t["signal_id"],
                           "text": f"{t['name']} · {t['result_text']} ({net}원)"})
        elif t["invalid"]:
            events.append({"at": t["exit_time"], "time": t["exit_time"][11:16],
                           "signal_id": t["signal_id"],
                           "text": f"{t['name']} · {t['result_text']}"})
    return sorted(events, key=lambda e: e["at"], reverse=True)


# ---- 통과한 규칙과 지금 연습하는 규칙 ---------------------------------------------
def verdict_match(cfg: AppConfig, result: dict[str, Any] | None,
                  later: AppConfig | None = None) -> dict[str, Any]:
    """과거로 시험을 통과한 규칙과 지금 설정이 같은가.

    과거 시험은 여러 조합 가운데 하나를 골라 통과시킨다. 연습 매매가 다른 설정으로 돌면
    통과한 규칙을 연습하는 것이 아니다. 종목군별로 지문을 비교한다.

    same: 지금 설정과 같은 종목군, scheduled: 다음 거래일부터 같아질 종목군,
    stale: 시험한 뒤에 다른 설정이 바뀌어 다시 시험해야 하는 종목군.
    """
    current = engine.config_fingerprint(cfg.strategy, cfg.risk)
    groups = (result or {}).get("groups") or {}
    passed = [name for name, g in groups.items() if g.get("passed")]
    same = [name for name in passed if groups[name].get("rules") == current]
    # 시험한 뒤에 조합에 들어 있지 않은 설정(금액, 하루 횟수, 비용, 보유 시간 등)이 바뀌었으면
    # 조합을 옮겨도 시험한 규칙이 되지 않는다. 다시 시험해야 한다.
    stale = [name for name in passed if name not in same and groups[name].get("combo")
             and engine.config_fingerprint(
                 engine.apply_combo(cfg.strategy, groups[name]["combo"]), cfg.risk)
             != groups[name].get("rules")]
    # later: 기다리는 변경까지 적용된 설정. 다음 거래일에 같아질 종목군을 가린다.
    ahead = engine.config_fingerprint(later.strategy, later.risk) if later else None
    scheduled = [name for name in passed
                 if name not in same and ahead and groups[name].get("rules") == ahead]
    return {"passed": passed, "same": same, "stale": stale, "scheduled": scheduled,
            "match": None if not passed else bool(same)}


def rules_match(cfg: AppConfig, result: dict[str, Any] | None) -> dict[str, Any]:
    """verdict_match 에, 기다리는 설정 변경이 있으면 그것이 적용된 뒤의 비교까지 더한다."""
    later = (AppConfig.load(today=next_weekday(today_kst())) if pending_overrides() else None)
    return verdict_match(cfg, result, later)


def combo_text(combo: dict[str, Any]) -> str:
    """조합을 한 문장으로 (화면의 확인 창과 목록에 쓴다)."""
    parts = [f"목표 {combo['take_profit_rate'] * 100:.2g}% · 손절 "
             f"{abs(combo['stop_loss_rate']) * 100:.2g}%",
             f"{abs(combo['min_drop_rate']) * 100:.2g}~{abs(combo['max_drop_rate']) * 100:.2g}% "
             "빠졌을 때만",
             f"장 시작 {combo['skip_open_minutes']}분 뒤부터",
             "지수가 급락 중이면 쉼" if combo.get("market_filter") else "지수 급락 확인 없음"]
    return ", ".join(parts)


def combo_plan(cfg: AppConfig, combo: dict[str, Any]) -> dict[str, Any]:
    """통과한 조합을 연습 설정으로 옮기는 patch 와, 바로 적용해도 되는지.

    조합은 통째로 적용한다 (일부만 적용하면 시험한 적 없는 규칙이 된다). 손절이 지금보다
    넓어지면 한도를 넓히는 변경이므로 다음 거래일부터 적용한다.
    """
    current_sl = float(cfg.strategy.get("exit", {}).get("stop_loss_rate", -0.005))
    return {"patch": engine.combo_patch(combo, cfg.strategy),
            "later": float(combo["stop_loss_rate"]) < current_sl - 1e-12}


# ---- 실전까지 5단계 ----------------------------------------------------------
def journey(*, connected: bool, has_keys: bool, cover_days: int, verdict: str | None,
            paper: dict[str, Any], demo: bool = False,
            rules_match: bool | None = None) -> list[dict[str, Any]]:
    """각 단계의 상태: done / current / locked. 앞 단계를 통과해야 다음이 열린다.

    rules_match: 통과한 규칙과 지금 연습 설정이 같은가 (verdict_match). False 면 3단계는
    끝난 것이 아니다: 통과한 것은 다른 규칙이다.
    """
    tested = verdict == "pass" and rules_match is not False
    if demo:
        done = [True, True, True, False, False]
    else:
        done = [connected, cover_days >= NEED_DAYS, tested, bool(paper.get("passed")), False]
    if connected:
        connect_text = "토스증권 계좌와 연결했어요"
    elif has_keys:
        connect_text = "키는 넣었어요. 연결을 확인해 주세요"
    else:
        connect_text = "설정에서 토스증권 키를 넣어 주세요"
    verdict_text = {
        "pass": ("지난 기록에서 규칙이 통했어요" if tested else
                 "통과한 규칙과 지금 연습 규칙이 달라요. '과거로 시험'에서 맞춰 주세요"),
        "fail": "지난 기록에서 규칙이 통하지 않았어요",
        "hold": "기록이 모자라 아직 판단할 수 없어요",
    }.get(verdict or "", "아직 시험하지 않았어요")
    details = [
        connect_text,
        "지난 가격 기록을 모았어요" if cover_days >= NEED_DAYS
        else f"지난 가격 기록 {cover_days}일치 / {NEED_DAYS}일치 필요",
        verdict_text,
        paper_text(paper)
        + (f" (설정을 바꾸기 전 {paper['other']}번은 따로 세요)" if paper.get("other") else ""),
        "연습 결과가 기준을 넘으면 열려요 (아직 준비 중인 기능)",
    ]
    if demo:
        details[:3] = ["데모에서는 건너뜁니다"] * 3
        details[3] = "가상 데이터로 연습하는 중"
    titles = ["증권사 연결", "과거 데이터 받기", "과거로 시험", "연습 매매", "소액 실전"]
    steps = []
    current_found = False
    for i, (title, detail, is_done) in enumerate(zip(titles, details, done, strict=True)):
        if is_done:
            status = "done"
        elif not current_found and i < 4:
            status, current_found = "current", True
        else:
            status = "locked"
        steps.append({"n": i + 1, "title": title, "detail": detail, "status": status})
    return steps


# ---- 설정 --------------------------------------------------------------------
SETTING_FIELDS = {
    # 이름: (설정 경로, 최소, 최대, 정수 여부)
    "order_amount": (("risk", "capital", "max_order_amount_krw"), 10_000, 10_000_000, True),
    "max_daily_entries": (("risk", "capital", "max_daily_entries"), 1, 20, True),
    "take_profit_rate": (("strategy", "exit", "take_profit_2_rate"), 0.002, 0.05, False),
    "stop_loss_rate": (("strategy", "exit", "stop_loss_rate"), -0.05, -0.002, False),
    "max_hold_minutes": (("strategy", "exit", "max_hold_minutes"), 1, 120, True),
    "commission_rate": (("strategy", "costs", "commission_rate"), 0.0, 0.01, False),
    "sell_tax_rate_stock": (("strategy", "costs", "sell_tax_rate_stock"), 0.0, 0.01, False),
}
_SETTING_DEFAULTS = {"order_amount": 300_000, "max_daily_entries": 5, "take_profit_rate": 0.009,
                     "stop_loss_rate": -0.005, "max_hold_minutes": 15, "commission_rate": 0.00015,
                     "sell_tax_rate_stock": 0.0020}


# 이 방향으로 바꾸면 잃을 수 있는 돈이 커진다 (+1: 값을 올릴 때, -1: 값을 내릴 때).
# 이런 변경은 바로 적용하지 않고 다음 거래일부터 적용한다. 손실 중에 한도를 넓히는 것이
# 가장 흔한 실수이기 때문이다. 조이는 변경은 바로 적용한다.
LOOSEN_DIRECTION = {"order_amount": 1, "max_daily_entries": 1, "stop_loss_rate": -1}
# 비용은 기본 설정 파일의 값 아래로 내릴 수 없다 (비용을 낮추면 결과가 실제보다 좋아 보인다).
COST_FIELDS = ("commission_rate", "sell_tax_rate_stock")
SETTING_LABELS = {
    "order_amount": "한 번에 살 금액", "max_daily_entries": "하루 최대 횟수",
    "take_profit_rate": "목표", "stop_loss_rate": "손절", "max_hold_minutes": "최대 보유 시간",
    "commission_rate": "수수료", "sell_tax_rate_stock": "주식 거래세",
}


def settings_plan(values: dict[str, Any], current: dict[str, float],
                  base: dict[str, float] | None = None) -> dict[str, Any]:
    """받은 값을 '바로 적용할 것(now)'과 '다음 거래일부터 적용할 것(later)'으로 나눈다.

    base: 기본 설정 파일의 값. 주면 비용 항목을 그 아래로 내리는 요청을 거부한다.
    """
    now_values: dict[str, Any] = {}
    later_values: dict[str, Any] = {}
    for name, raw in values.items():
        if not settings_patch({name: raw}, current):      # 검증 + 안 바뀐 값 건너뛰기
            continue
        value = float(raw)
        if base is not None and name in COST_FIELDS and value < base[name] - 1e-12:
            raise ValueError(f"{SETTING_LABELS[name]}({name}): 기본 설정보다 낮출 수 없어요. "
                             "실제 요율이 더 낮다면 config/strategy.yaml 을 직접 고쳐 주세요")
        direction = LOOSEN_DIRECTION.get(name, 0)
        if (value - current[name]) * direction > 0:
            later_values[name] = raw
        else:
            now_values[name] = raw
    return {"now": settings_patch(now_values, current),
            "later": settings_patch(later_values, current),
            "later_fields": list(later_values)}


def pending_settings() -> list[dict[str, Any]]:
    """아직 적용되지 않은(다음 거래일을 기다리는) 설정 변경들."""
    out = []
    for item in pending_overrides():
        for name, (path, _lo, _hi, _is_int) in SETTING_FIELDS.items():
            node: Any = item["patch"]
            for key in path:
                node = node.get(key) if isinstance(node, dict) else None
            if isinstance(node, (int, float)):
                out.append({"name": name, "label": SETTING_LABELS[name], "value": node,
                            "from": item["from"]})
    return out


def read_settings(cfg: AppConfig) -> dict[str, float]:
    out = {}
    for name, (path, _lo, _hi, is_int) in SETTING_FIELDS.items():
        node: Any = {"strategy": cfg.strategy, "risk": cfg.risk}
        for key in path:
            node = node.get(key, {}) if isinstance(node, dict) else {}
        value = node if isinstance(node, (int, float)) else _SETTING_DEFAULTS[name]
        out[name] = int(value) if is_int else float(value)
    return out


def settings_patch(values: dict[str, Any],
                   current: dict[str, float] | None = None) -> dict[str, Any]:
    """화면에서 받은 값을 검증해 local.yaml 에 쓸 patch 로 바꾼다. 범위를 벗어나면 ValueError.

    current(지금 적용 중인 값)를 주면 그와 같은 항목은 뺀다. 손대지 않은 값까지 저장하면
    나중에 기본 설정 파일을 고쳐도 반영되지 않기 때문이다.
    """
    patch: dict[str, Any] = {}
    for name, raw in values.items():
        if name not in SETTING_FIELDS:
            raise ValueError(f"알 수 없는 설정: {name}")
        path, lo, hi, is_int = SETTING_FIELDS[name]
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{name}: 숫자가 아니에요") from None
        if not math.isfinite(value) or not (lo <= value <= hi):
            raise ValueError(f"{name}: {lo} ~ {hi} 사이여야 해요")
        value = round(value) if is_int else round(value, 6)
        if current is not None and math.isclose(value, current.get(name, math.nan),
                                                rel_tol=0, abs_tol=1e-9):
            continue
        node = patch
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
    return patch


def now_kst() -> datetime:
    return datetime.now(repo.KST)
