"""백테스트 실행: DB 로딩, 기간 분할, 가설 그리드, 표본 외 검증.

과최적화 방지 원칙 (docs/PROFIT_PLAN.md 3단계):
- 가설 그리드는 strategy.yaml 에 미리 적어둔 소수 조합만 돌린다.
- 거래일 앞 train_ratio 로 조합을 고르고, 나머지(표본 외)는 고른 조합 하나만 평가한다.
- 통과 기준은 표본 외 기대값 > 0 이고 신뢰구간 하한 > 0.
"""
from __future__ import annotations

import itertools
import sqlite3
from dataclasses import asdict, replace
from datetime import date
from typing import Any

from ..bars import Bar, from_rows, group_by_day
from ..costs import CostModel, is_etf_like
from ..db import repository as repo
from ..strategy.detector import DetectorParams
from . import engine, metrics

Data = dict[str, dict[date, list[Bar]]]


def load_data(
    conn: sqlite3.Connection, costs_cfg: dict[str, Any] | None, market: str = "KR"
) -> tuple[Data, dict[str, CostModel], dict[str, str]]:
    """DB 의 1분봉을 종목·거래일별로 읽는다. 반환: (data, 비용모델, 종목군)."""
    data: Data = {}
    costs: dict[str, CostModel] = {}
    groups: dict[str, str] = {}
    for s in repo.list_symbols_with_candles(conn, "1m"):
        if s["market"] != market:
            continue
        bars = from_rows(repo.fetch_candles(conn, s["id"], "1m"))
        if not bars:
            continue
        data[s["id"]] = group_by_day(bars)
        costs[s["id"]] = CostModel.from_config(costs_cfg, s["security_type"])
        groups[s["id"]] = "ETF" if is_etf_like(s["security_type"]) else "STOCK"
    return data, costs, groups


def all_days(data: Data) -> list[date]:
    return sorted({d for by_day in data.values() for d in by_day})


def split_days(days: list[date], train_ratio: float) -> tuple[set[date], set[date]]:
    """시간순 분할. 앞쪽이 표본 내, 뒤쪽이 표본 외."""
    cut = int(len(days) * train_ratio)
    return set(days[:cut]), set(days[cut:])


def build_market_filter(data: Data, proxy_id: str | None, lookback_minutes: int = 5,
                        min_return: float = -0.005) -> engine.MarketFilter | None:
    if not proxy_id or proxy_id not in data:
        return None
    closes = {b.ts: b.close for bars in data[proxy_id].values() for b in bars}
    return engine.MarketFilter(closes=closes, lookback_minutes=lookback_minutes,
                               min_return=min_return)


def guard_filter(data: Data, strategy_cfg: dict[str, Any] | None) -> engine.MarketFilter | None:
    """strategy.yaml 의 market_guard 로 만든 필터 (실시간 감시가 쓰는 것과 같은 값).

    꺼져 있거나 지수 대용 종목의 1분봉이 없으면 None.
    """
    g = engine.MarketFilter.params_from_config(strategy_cfg)
    if g is None:
        return None
    return build_market_filter(data, g["proxy"], g["lookback_minutes"], g["min_return"])


def grid_combos(grid: dict[str, Any] | None, has_proxy: bool) -> list[dict[str, Any]]:
    grid = grid or {}
    tp_sl = grid.get("tp_sl") or [[0.009, -0.005]]
    drops = grid.get("drop_ranges") or [[-0.012, -0.035]]
    skips = grid.get("skip_open_minutes") or [10]
    mfs = grid.get("market_filter") or [False]
    if not has_proxy:
        mfs = [False]
    combos = []
    for (tp, sl), (shallow, deep), skip, mf in itertools.product(tp_sl, drops, skips, mfs):
        combos.append({
            "take_profit_rate": float(tp), "stop_loss_rate": float(sl),
            "min_drop_rate": float(shallow), "max_drop_rate": float(deep),
            "skip_open_minutes": int(skip), "market_filter": bool(mf),
        })
    return combos


def _run_combo(
    data: Data,
    costs: dict[str, CostModel],
    combo: dict[str, Any],
    det: DetectorParams,
    ex: engine.ExitParams,
    session: engine.SessionParams,
    limits: engine.LimitParams,
    mfilter: engine.MarketFilter | None,
    days: set[date] | None,
    cache: engine.SignalCache | None = None,
) -> list[engine.Trade]:
    det2 = replace(det, min_drop_rate=combo["min_drop_rate"], max_drop_rate=combo["max_drop_rate"])
    ex2 = replace(ex, take_profit_rate=combo["take_profit_rate"],
                  stop_loss_rate=combo["stop_loss_rate"])
    ses2 = replace(session, skip_open_minutes=combo["skip_open_minutes"])
    return engine.run(data, costs, det2, ex2, ses2, limits,
                      mfilter if combo["market_filter"] else None, days, cache)


def _summ(trades: list[engine.Trade], alpha: float = 0.10) -> dict[str, Any]:
    """거래 목록의 요약. 신뢰구간은 거래일을 통째로 다시 뽑아 계산한다."""
    trades = sorted(trades, key=lambda t: t.entry_time)
    return metrics.summarize([t.net_rate for t in trades], [t.result for t in trades],
                             days=[t.entry_time[:10] for t in trades], alpha=alpha)


def base_combo(det: DetectorParams, ex: engine.ExitParams,
               session: engine.SessionParams) -> dict[str, Any]:
    return {
        "take_profit_rate": ex.take_profit_rate, "stop_loss_rate": ex.stop_loss_rate,
        "min_drop_rate": det.min_drop_rate, "max_drop_rate": det.max_drop_rate,
        "skip_open_minutes": session.skip_open_minutes, "market_filter": False,
    }


def run_single(
    data: Data, costs: dict[str, CostModel], groups: dict[str, str],
    det: DetectorParams, ex: engine.ExitParams, session: engine.SessionParams,
    limits: engine.LimitParams, mfilter: engine.MarketFilter | None = None,
) -> dict[str, Any]:
    """현재 설정 그대로 전체 기간을 돌린다. 종목군별 결과 반환.

    mfilter: 지수 급락 필터 (guard_filter). 실시간 감시가 켜고 도는 설정이면 여기서도 켠다.
    """
    combo = dict(base_combo(det, ex, session), market_filter=mfilter is not None)
    out: dict[str, Any] = {"mode": "single", "combo": combo, "groups": {}}
    for group in sorted(set(groups.values())):
        sub = {sid: v for sid, v in data.items() if groups[sid] == group}
        trades = _run_combo(sub, costs, combo, det, ex, session, limits, mfilter, None)
        out["groups"][group] = {"metrics": _summ(trades), "trades": trades,
                                "symbols": sorted(sub), "days": len(all_days(sub))}
    return out


STRESS_COST = 0.0005        # 왕복 비용이 이만큼 더 들어도 남아야 통과 (비용 가정의 오차 여유)


def sibling_median(rows: list[dict[str, Any]], best: dict[str, Any]) -> float | None:
    """1등 조합과 한 가지만 다른 조합들의 표본 내 기대값 중앙값.

    1등만 좋고 이웃들은 나쁘면, 그 조합이 좋았던 것이 우연일 가능성이 높다.
    """
    keys = list(best)
    near = sorted(
        r["in_sample"]["expectancy"] for r in rows
        if r["in_sample"]["n"] > 0 and sum(r["combo"][k] != best[k] for k in keys) == 1
    )
    if not near:
        return None
    mid = len(near) // 2
    return near[mid] if len(near) % 2 else (near[mid - 1] + near[mid]) / 2


def grid_guard(guard: dict[str, Any] | None,
               bt_cfg: dict[str, Any] | None) -> tuple[str | None, int, float]:
    """그리드의 '지수 급락이면 쉼' 조합이 쓸 (대용 종목, 몇 분, 수익률 기준).

    engine.apply_combo 가 연습 설정에 옮길 때 쓰는 값과 같아야 한다.
    """
    g = guard or {}
    return (g.get("proxy") or (bt_cfg or {}).get("market_proxy"),
            int(g.get("lookback_minutes", 5)), float(g.get("min_return", -0.005)))


def run_grid(
    data: Data, costs: dict[str, CostModel], groups: dict[str, str],
    det: DetectorParams, ex: engine.ExitParams, session: engine.SessionParams,
    limits: engine.LimitParams, bt_cfg: dict[str, Any] | None,
    alphas: dict[str, float] | None = None,
    guard: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """가설 그리드를 표본 내에서 돌리고, 가장 좋은 조합만 표본 외에서 검증한다.

    통과하려면 표본 외에서 (1) 거래 수가 충분하고 (2) 기대값과 거래일 단위 신뢰구간 하한이
    양수이며, 가정을 불리하게 바꿔도 남아야 한다: (3) 왕복 비용이 0.05%p 더 들 때,
    (4) 목표가를 한 칸 지나쳐야 팔린다고 볼 때. 그리고 (5) 1등과 한 가지만 다른 조합들도
    표본 내에서 대체로 남아야 한다.
    alphas: 종목군별 유의수준. 같은 검증 구간을 여러 번 봤으면 작게 준다 (verdict.py).
    guard: strategy.yaml 의 market_guard. '지수 급락이면 쉼' 조합을 시험할 때 실시간 감시가
        쓸 값(대용 종목, 몇 분, 몇 %)과 같은 값으로 시험한다. 통과한 조합을 연습 설정에
        옮기면 이 값으로 돌기 때문이다.
    """
    bt_cfg = bt_cfg or {}
    train_ratio = float(bt_cfg.get("train_ratio", 0.7))
    min_in = int(bt_cfg.get("min_trades_in_sample", 30))
    min_out = int(bt_cfg.get("min_trades_out_of_sample", 50))
    mfilter = build_market_filter(data, *grid_guard(guard, bt_cfg))
    combos = grid_combos(bt_cfg.get("grid"), has_proxy=mfilter is not None)

    out: dict[str, Any] = {"mode": "grid", "n_combos": len(combos), "groups": {},
                           "market_filter_available": mfilter is not None}
    for group in sorted(set(groups.values())):
        sub = {sid: v for sid, v in data.items() if groups[sid] == group}
        days = all_days(sub)
        train, test = split_days(days, train_ratio)
        cache = engine.SignalCache()      # 조합마다 같은 신호 판단을 다시 계산하지 않는다
        rows = []
        for combo in combos:
            m = _summ(_run_combo(sub, costs, combo, det, ex, session, limits, mfilter, train,
                                 cache))
            rows.append({"combo": combo, "in_sample": m})
        eligible = [r for r in rows if r["in_sample"]["n"] >= min_in]
        best = max(eligible, key=lambda r: r["in_sample"]["expectancy"], default=None)
        result: dict[str, Any] = {
            "symbols": sorted(sub), "days": len(days),
            "train_days": len(train), "test_days": len(test),
            "rows": sorted(rows, key=lambda r: r["in_sample"]["expectancy"], reverse=True),
            "best": None, "passed": False,
            "reasons": [f"표본 내 거래 {min_in}회 이상인 조합 없음"],
        }
        if best is not None:
            oos_trades = _run_combo(sub, costs, best["combo"], det, ex, session, limits,
                                    mfilter, test, cache)
            alpha = (alphas or {}).get(group, 0.10)
            oos = _summ(oos_trades, alpha)
            _ok, reasons = metrics.passes(oos, min_out)
            if best["in_sample"]["expectancy"] <= 0:
                reasons.insert(0, "표본 내에서도 기대값이 양수인 조합 없음")
            strict = _summ(_run_combo(sub, costs, best["combo"], det,
                                      replace(ex, tp_through_ticks=1), session, limits,
                                      mfilter, test, cache))
            near = sibling_median(rows, best["combo"])
            stress = {"cost": oos["expectancy"] - STRESS_COST if oos["n"] else 0.0,
                      "strict_fill": strict["expectancy"], "siblings": near}
            if oos["n"] and stress["cost"] <= 0:
                reasons.append("비용이 조금만 더 들어도 남지 않음")
            if oos["n"] and stress["strict_fill"] <= 0:
                reasons.append("목표가를 한 칸 지나쳐야 팔린다고 보면 남지 않음")
            if near is not None and near <= 0:
                reasons.append("비슷한 설정들에서는 남지 않음")
            result.update({"best": {"combo": best["combo"], "in_sample": best["in_sample"],
                                    "out_of_sample": oos, "trades": oos_trades},
                           "passed": not reasons, "reasons": reasons,
                           "alpha": alpha, "stress": stress})
        out["groups"][group] = result
    return out


def params_snapshot(det: DetectorParams, ex: engine.ExitParams, session: engine.SessionParams,
                    limits: engine.LimitParams, costs_cfg: dict[str, Any] | None,
                    combo: dict[str, Any]) -> dict[str, Any]:
    """재현용 파라미터 기록 (backtest_runs.params_json)."""
    ses = asdict(session)
    ses["open"], ses["close"] = session.open.isoformat(), session.close.isoformat()
    det2 = replace(det, min_drop_rate=combo["min_drop_rate"], max_drop_rate=combo["max_drop_rate"])
    ex2 = replace(ex, take_profit_rate=combo["take_profit_rate"],
                  stop_loss_rate=combo["stop_loss_rate"])
    ses2 = replace(session, skip_open_minutes=combo["skip_open_minutes"])
    # 지문에는 이 조합이 실제로 쓴 값을 넣는다 (같은 값으로 한 연습 매매와 맞춰 볼 수 있게).
    return {"detector": asdict(det), "exit": asdict(ex), "session": ses,
            "limits": asdict(limits), "costs": costs_cfg or {}, "combo": combo,
            "config_hash": engine.params_fingerprint(
                det2, ex2, ses2, limits, costs_cfg,
                {"market_filter": bool(combo["market_filter"])})}
