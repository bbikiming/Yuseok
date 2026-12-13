"""지난 가격으로 같은 규칙을 돌려 본다 ("지난 성적표").

판단에는 rules.py 의 함수를 그대로 쓴다. 실제로 점검할 때와 지난 기록을 계산할 때의 규칙이
달라지지 않게 하기 위해서다.

실행 가정 (docs/STRATEGY_REVIEW.md 의 시험과 같다):
- 추세: t일 종가로 판단 → t+1일 종가에 사고판다 → t+2일의 수익부터 반영.
- 공포 주간: t일 종가로 판단 → t+1일 종가에 사서 hold_days 거래일 뒤 종가에 판다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from . import rules
from .prices import Series
from .settings import Pair, SlowConfig

MIN_PERIOD_DAYS = 300      # 이보다 짧은 구간은 따로 보여 주지 않는다


@dataclass(frozen=True)
class Stats:
    start: date
    end: date
    cagr: float              # 연 수익률
    max_drawdown: float      # 가장 깊은 하락 (음수)
    worst_year: int
    worst_year_return: float
    multiple: float          # 1원이 몇 원이 됐나


def _stats(days: list[date], returns: list[float]) -> Stats:
    equity, peak, deepest = 1.0, 1.0, 0.0
    by_year: dict[int, float] = {}
    for d, r in zip(days, returns, strict=True):
        equity *= 1 + r
        peak = max(peak, equity)
        deepest = min(deepest, equity / peak - 1)
        by_year[d.year] = by_year.get(d.year, 1.0) * (1 + r)
    years = max((days[-1] - days[0]).days / 365.25, 1e-9)
    cagr = equity ** (1 / years) - 1 if equity > 0 else -1.0
    year, value = min(by_year.items(), key=lambda kv: kv[1])
    return Stats(days[0], days[-1], cagr, deepest, year, value - 1, equity)


def hold_returns(signal: Series, hold: Series, leverage: int, rate: Series | None,
                 expense: float) -> tuple[list[float | None], date | None]:
    """보유 종목의 하루 수익률 (signal 의 날짜에 맞춤)과, 실제 가격이 시작되는 날.

    보유 종목이 생기기 전의 날은 (지수 수익률 × 배수 − 차입 이자 − 보수)로 만든다. rate 가
    없으면 만들지 않고 None 으로 둔다.
    """
    real = dict(zip(hold.days, hold.closes, strict=True))
    rates = dict(zip(rate.days, rate.closes, strict=True)) if rate else {}
    out: list[float | None] = [None]
    rf = 0.0
    for i in range(1, len(signal)):
        d, p = signal.days[i], signal.days[i - 1]
        if d in rates:
            rf = rates[d] / 100
        if d in real and p in real:
            out.append(real[d] / real[p] - 1)
        elif rate is not None:
            under = signal.closes[i] / signal.closes[i - 1] - 1
            out.append(leverage * under - (leverage - 1) * rf / 252 - expense / 252)
        else:
            out.append(None)
    return out, (hold.days[0] if hold.days else None)


def trend_states(signal: Series, p: rules.TrendParams) -> list[str | None]:
    """날마다의 추세 상태. 그날까지의 종가만 본다."""
    out: list[str | None] = []
    for i in range(len(signal)):
        reading = rules.trend(signal.closes[max(0, i + 1 - p.sma_days): i + 1], p)
        out.append(reading.state if reading else None)
    return out


def trend_history(pair: Pair, signal: Series, hold: Series, cfg: SlowConfig,
                  rate: Series | None = None) -> dict[str, Any]:
    r_hold, real_from = hold_returns(signal, hold, pair.leverage, rate, cfg.expense)
    states = trend_states(signal, cfg.trend)
    n = len(signal)
    first = cfg.trend.sma_days + 1
    while first < n and r_hold[first] is None:
        first += 1
    if n - first < MIN_PERIOD_DAYS:
        return {"pair": pair.name, "periods": [], "real_from": real_from, "changes": []}
    holding = [False] * n
    for i in range(first, n):
        holding[i] = states[i - 2] == rules.HOLD
    days = list(signal.days[first:])
    strat, switched = [], []
    for i in range(first, n):
        r = (r_hold[i] or 0.0) if holding[i] else 0.0
        change = holding[i] != holding[i - 1]
        if change:
            r -= cfg.switch_cost
        strat.append(r)
        switched.append(change)
    under = [signal.closes[i] / signal.closes[i - 1] - 1 for i in range(first, n)]
    lev = [r_hold[i] or 0.0 for i in range(first, n)]
    spans = [("전체", days[0], days[-1])]
    if cfg.trend_published and days[0] < cfg.trend_published < days[-1]:
        spans += [("규칙 공개 전", days[0], cfg.trend_published),
                  ("규칙 공개 뒤", cfg.trend_published, days[-1])]
    periods = []
    for label, lo, hi in spans:
        idx = [k for k, d in enumerate(days) if lo <= d <= hi]
        if len(idx) < MIN_PERIOD_DAYS:
            continue
        dd = [days[k] for k in idx]
        years = (dd[-1] - dd[0]).days / 365.25
        n_switch = sum(1 for k in idx[1:] if switched[k])
        periods.append({
            "label": label,
            "rule": _stats(dd, [strat[k] for k in idx]),
            "hold_always": _stats(dd, [lev[k] for k in idx]),
            "index": _stats(dd, [under[k] for k in idx]),
            "switches": n_switch, "switches_per_year": n_switch / years,
            "time_in_market": sum(1 for k in idx if holding[first + k]) / len(idx),
        })
    changes = [(signal.days[i], states[i]) for i in range(1, n)
               if states[i] and states[i - 1] and states[i] != states[i - 1]]
    return {"pair": pair.name, "periods": periods, "real_from": real_from,
            "synthetic": rate is not None and real_from is not None and days[0] < real_from,
            "changes": changes}


def panic_history(pair: Pair, signal: Series, hold: Series, fear: Series,
                  cfg: SlowConfig) -> dict[str, Any]:
    p = cfg.panic
    need = p.lookback_days + p.history_days + 1
    price = dict(zip(hold.days, hold.closes, strict=True))
    vix = dict(zip(fear.days, fear.closes, strict=True))
    cost, n = cfg.switch_cost, len(signal)

    def trade(i: int) -> float | None:
        """i 일의 신호로 i+1 일 종가에 사서 hold_days 뒤 종가에 판 결과 (비용 뒤)."""
        if i + 1 + p.hold_days >= n:
            return None
        buy, sell = price.get(signal.days[i + 1]), price.get(signal.days[i + 1 + p.hold_days])
        if not buy or not sell:
            return None
        return sell * (1 - cost) / (buy * (1 + cost)) - 1

    events, anyday, busy_until = [], [], -1
    for i in range(need - 1, n):
        result = trade(i)
        if result is not None:
            anyday.append(result)
        day = signal.days[i]
        reading = rules.panic_week(signal.closes[i + 1 - need: i + 1], vix.get(day), p)
        if not reading or not reading.signal or i <= busy_until or result is None:
            continue
        events.append({"signal_day": day, "buy_day": signal.days[i + 1],
                       "sell_day": signal.days[i + 1 + p.hold_days], "return": result,
                       "week_return": reading.week_return, "vix": reading.vix})
        busy_until = i + 1 + p.hold_days
    returns = [e["return"] for e in events]
    span_years = ((signal.days[-1] - signal.days[need - 1]).days / 365.25) if n >= need else 0.0
    return {
        "pair": pair.name, "symbol": hold.symbol, "events": events, "n": len(events),
        "mean": sum(returns) / len(returns) if returns else None,
        "win_rate": sum(1 for r in returns if r > 0) / len(returns) if returns else None,
        "worst": min(returns) if returns else None,
        "per_year": len(events) / span_years if span_years else None,
        "anyday_mean": sum(anyday) / len(anyday) if anyday else None,
        "start": signal.days[need - 1] if n >= need else None,
        "end": signal.days[-1] if n else None,
    }
