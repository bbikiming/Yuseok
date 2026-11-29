"""과거로 시험의 판정: 통과 / 통과 못 함 / 판정 보류.

화면과 CLI 가 같은 절차를 쓴다. runner.run_grid 가 계산하고, 여기서는
- 같은 검증 구간을 몇 번째 보는지 세어 기준(유의수준)을 높이고,
- 종목군별 결과를 화면이 쓰기 좋은 모양과 쉬운 말로 바꾼다.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from ..risk import fingerprint
from ..strategy.detector import DetectorParams
from . import engine, runner

BASE_ALPHA = 0.10

# metrics.passes / run_grid 의 사유 → 화면에 보여줄 문장
_PLAIN = (
    ("표본 내 거래", "규칙을 고를 만큼의 거래가 없었어요"),
    ("표본 내에서도", "고른 구간에서도 남는 설정이 없었어요"),
    ("거래 수 부족", "확인 구간의 거래 수가 모자라요"),
    ("거래일 수 부족", "확인 구간의 거래일 수가 모자라요"),
    ("기대값 음수", "수수료·세금을 빼면 평균적으로 잃었어요"),
    ("신뢰구간 하한", "남긴 했지만 운일 수 있어요 (날마다 결과가 크게 달랐어요)"),
    ("비용이 조금만", "수수료나 체결 가격이 조금만 불리해도 남지 않아요"),
    ("목표가를 한 칸", "목표가에 딱 닿기만 한 경우를 빼면 남지 않아요"),
    ("비슷한 설정", "비슷한 다른 설정들은 남지 않았어요 (이 설정만 우연히 좋았을 수 있어요)"),
)


def plain_reason(reason: str) -> str:
    for head, text in _PLAIN:
        if reason.startswith(head):
            return text
    return reason


def rules_hash(det: DetectorParams, ex: engine.ExitParams, session: engine.SessionParams,
               limits: engine.LimitParams, costs_cfg: dict[str, Any] | None,
               bt_cfg: dict[str, Any] | None, guard: dict[str, Any] | None = None) -> str:
    """시험에 넣은 규칙 묶음의 지문. 이것이 달라지면 '다른 규칙으로 다시 본 것'이다."""
    bt = bt_cfg or {}
    return fingerprint(det, ex, session, limits, costs_cfg or {}, bt.get("grid") or {},
                       bt.get("train_ratio", 0.7), list(runner.grid_guard(guard, bt)))


def register_looks(conn: sqlite3.Connection, data: runner.Data, groups: dict[str, str],
                   bt_cfg: dict[str, Any] | None, rules: str) -> dict[str, dict[str, Any]]:
    """종목군별로 이번 검증 구간을 기록하고, 그 구간을 본 횟수와 적용할 유의수준을 돌려준다.

    같은 구간을 서로 다른 규칙으로 k 번 봤으면 유의수준을 0.10 / k 로 낮춘다 (본페로니 보정).
    같은 규칙으로 다시 돌리는 것은 새로 본 것이 아니다. 기록이 늘어 검증 구간이 바뀌면 새로 센다.
    """
    ratio = float((bt_cfg or {}).get("train_ratio", 0.7))
    out: dict[str, dict[str, Any]] = {}
    for group in sorted(set(groups.values())):
        sub = {sid: v for sid, v in data.items() if groups[sid] == group}
        _train, test = runner.split_days(runner.all_days(sub), ratio)
        if not test:
            continue
        first, last = min(test).isoformat(), max(test).isoformat()
        conn.execute("INSERT OR IGNORE INTO verdict_looks(grp, oos_first, oos_last, rules_hash) "
                     "VALUES (?,?,?,?)", (group, first, last, rules))
        looks = conn.execute("SELECT COUNT(*) FROM verdict_looks WHERE grp = ? AND oos_first = ? "
                             "AND oos_last = ?", (group, first, last)).fetchone()[0]
        out[group] = {"looks": looks, "alpha": BASE_ALPHA / max(1, looks),
                      "oos_first": first, "oos_last": last}
    conn.commit()
    return out


def evaluate(conn: sqlite3.Connection, strategy_cfg: dict[str, Any],
             risk_cfg: dict[str, Any], need_days: int) -> dict[str, Any]:
    """지난 기록으로 시험해 판정한다. 종목군(일반 주식 / ETF)마다 따로 판정한다."""
    data, costs, groups = runner.load_data(conn, strategy_cfg.get("costs"))
    days = len(runner.all_days(data)) if data else 0
    if days < need_days:
        return {"verdict": "hold", "days": days, "groups": {},
                "reasons": [f"기록이 {days}일치뿐이에요. {need_days}일치 이상 필요해요."]}
    det = DetectorParams.from_config(strategy_cfg)
    ex = engine.ExitParams.from_config(strategy_cfg)
    session = engine.SessionParams.from_config(strategy_cfg)
    limits = engine.LimitParams.from_config(risk_cfg, strategy_cfg)
    bt_cfg = strategy_cfg.get("backtest")
    guard = strategy_cfg.get("market_guard")
    rules = rules_hash(det, ex, session, limits, strategy_cfg.get("costs"), bt_cfg, guard)
    looks = register_looks(conn, data, groups, bt_cfg, rules)
    res = runner.run_grid(data, costs, groups, det, ex, session, limits, bt_cfg,
                          {g: v["alpha"] for g, v in looks.items()}, guard)
    out_groups: dict[str, Any] = {}
    for name, g in res["groups"].items():
        best = g["best"]
        oos = best["out_of_sample"] if best else None
        combo = best["combo"] if best else None
        conn.execute("UPDATE verdict_looks SET passed = ? WHERE grp = ? AND rules_hash = ? "
                     "AND oos_first = ? AND oos_last = ?",
                     (int(bool(g["passed"])), name, rules,
                      looks.get(name, {}).get("oos_first"), looks.get(name, {}).get("oos_last")))
        out_groups[name] = {
            "passed": bool(g["passed"]),
            "reasons": [plain_reason(r) for r in g["reasons"]],
            "trades": oos["n"] if oos else 0,
            "trade_days": oos["days"] if oos else 0,
            "expectancy": oos["expectancy"] if oos else None,
            "positive_rate": oos["positive_rate"] if oos else None,
            "worst_day": oos["worst_day"] if oos else None,
            "symbols": len(g["symbols"]), "test_days": g["test_days"],
            "looks": looks.get(name, {}).get("looks", 1),
            "combos": res["n_combos"],
            "combo": combo,
            # 이 조합을 적용했을 때의 설정 지문. 연습 매매의 지문과 같아야 '같은 규칙'이다.
            "rules": (engine.config_fingerprint(engine.apply_combo(strategy_cfg, combo), risk_cfg)
                      if combo else None),
        }
    conn.commit()
    passed = [name for name, g in out_groups.items() if g["passed"]]
    return {"verdict": "pass" if passed else "fail", "days": days, "groups": out_groups,
            "passed_groups": passed,
            "reasons": [] if passed else ["수수료·세금을 빼면 남지 않았거나, 거래 수가 모자라요."]}
