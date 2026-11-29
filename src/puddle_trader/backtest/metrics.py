"""백테스트 성과 지표와 통과 기준.

판단 기준은 승률이 아니라 **비용 반영 기대값**이다. 표본이 작으면 우연히 양수가 나오므로
부트스트랩 신뢰구간 하한이 0보다 커야 통과로 본다.

같은 날의 거래는 그날 장세에 함께 좌우된다. 거래를 한 건씩 독립으로 다시 뽑으면 확신이
부풀려지므로, 거래일을 알면 **거래일을 통째로** 다시 뽑는다 (묶음 부트스트랩).
"""
from __future__ import annotations

import random
from typing import Any


def bootstrap_mean_ci(
    values: list[float], n_boot: int = 2000, alpha: float = 0.10, seed: int = 0,
    groups: list[Any] | None = None,
) -> tuple[float, float]:
    """평균의 (1-alpha) 부트스트랩 신뢰구간. 재현 가능하도록 seed 고정.

    groups: 각 값이 속한 묶음(거래일). 주면 묶음을 통째로 다시 뽑는다. 묶음이 하나뿐이면
    흔들림을 잴 수 없으므로 구간을 (-inf, +inf) 로 돌려준다 (통과할 수 없다).
    """
    if not values:
        return (0.0, 0.0)
    rng = random.Random(seed)
    n = len(values)
    if groups is None:
        means = sorted(sum(rng.choices(values, k=n)) / n for _ in range(n_boot))
    else:
        by_group: dict[Any, list[float]] = {}
        for value, group in zip(values, groups, strict=True):
            by_group.setdefault(group, []).append(value)
        if len(by_group) < 2:
            return (float("-inf"), float("inf"))
        clusters = [(sum(v), len(v)) for v in by_group.values()]
        k = len(clusters)
        means = []
        for _ in range(n_boot):
            picked = rng.choices(clusters, k=k)
            means.append(sum(s for s, _ in picked) / sum(c for _, c in picked))
        means.sort()
    lo = means[int(n_boot * alpha / 2)]
    hi = means[min(n_boot - 1, int(n_boot * (1 - alpha / 2)))]
    return (lo, hi)


def summarize(net_rates: list[float], results: list[str] | None = None,
              days: list[Any] | None = None, alpha: float = 0.10) -> dict[str, Any]:
    """거래별 순수익률(시간순) → 요약 지표.

    days: 각 거래의 거래일. 주면 신뢰구간을 거래일 단위로 계산한다.
    alpha: 신뢰구간의 유의수준. 같은 검증 구간을 여러 번 볼수록 작게 준다 (기준이 높아진다).
    """
    n = len(net_rates)
    if n == 0:
        return {"n": 0, "expectancy": 0.0, "ci_low": 0.0, "ci_high": 0.0, "positive_rate": 0.0,
                "avg_win": 0.0, "avg_loss": 0.0, "max_consec_loss": 0, "max_drawdown": 0.0,
                "total": 0.0, "by_result": {}, "days": 0, "worst_day": 0.0}
    wins = [r for r in net_rates if r > 0]
    losses = [r for r in net_rates if r <= 0]
    streak = max_streak = 0
    equity = peak = max_dd = 0.0
    for r in net_rates:
        streak = streak + 1 if r <= 0 else 0
        max_streak = max(max_streak, streak)
        equity += r
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    ci_low, ci_high = bootstrap_mean_ci(net_rates, alpha=alpha, groups=days)
    per_day: dict[Any, float] = {}
    for r, d in zip(net_rates, days or [], strict=False):
        per_day[d] = per_day.get(d, 0.0) + r
    by_result: dict[str, int] = {}
    for res in results or []:
        by_result[res] = by_result.get(res, 0) + 1
    return {
        "n": n,
        "expectancy": sum(net_rates) / n,       # 거래당 평균 순수익률
        "ci_low": ci_low,
        "ci_high": ci_high,
        "positive_rate": len(wins) / n,         # 비용 후 수익으로 끝난 비율
        "avg_win": sum(wins) / len(wins) if wins else 0.0,
        "avg_loss": sum(losses) / len(losses) if losses else 0.0,
        "max_consec_loss": max_streak,
        "max_drawdown": max_dd,                 # 누적 순수익률 기준 최대 낙폭
        "total": sum(net_rates),
        "by_result": by_result,
        "days": len(per_day),                   # 거래가 있었던 날 수 (days 를 준 경우)
        "worst_day": min(per_day.values(), default=0.0),   # 가장 나빴던 하루의 합계
    }


def passes(m: dict[str, Any], min_trades: int = 50, min_days: int = 0) -> tuple[bool, list[str]]:
    """통과 기준: 거래 수(와 거래일 수) 충분 + 기대값 양수 + 신뢰구간 하한 양수."""
    reasons: list[str] = []
    if m["n"] < min_trades:
        reasons.append(f"거래 수 부족({m['n']}<{min_trades})")
    if min_days and m.get("days", 0) < min_days:
        reasons.append(f"거래일 수 부족({m.get('days', 0)}<{min_days})")
    if m["expectancy"] <= 0:
        reasons.append(f"기대값 음수({m['expectancy']:+.4%})")
    elif m["ci_low"] <= 0:
        reasons.append(f"신뢰구간 하한이 0 이하({m['ci_low']:+.4%})")
    return (not reasons), reasons
