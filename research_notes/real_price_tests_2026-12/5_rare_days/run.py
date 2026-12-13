"""드물게 크게 빠진 주에만 사기 (plan.py 의 규칙 그대로). 사용: python3 run.py <raw 폴더>"""
import json
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plan

RAW = Path(sys.argv[1])


def series(tk):
    raw = json.loads((RAW / f"{tk}.json").read_text())
    return {datetime.fromtimestamp(int(ts), timezone.utc).date(): v
            for ts, v in sorted(raw.items(), key=lambda kv: int(kv[0]))}


irx = {d: v[0] for d, v in series("IRX").items()}
vix = {d: v[0] for d, v in series("VIX").items()}


def rf_on(d, last=[0.0]):
    if irx.get(d) is not None:
        last[0] = irx[d] / 100
    return last[0]


def ci(values, groups, n_boot=3000, seed=0):
    """평균의 90% 구간. 같은 해의 사건은 함께 움직이므로 해를 통째로 다시 뽑는다."""
    by = {}
    for v, g in zip(values, groups):
        by.setdefault(g, []).append(v)
    if len(by) < 3:
        return (float("nan"), float("nan"))
    cl = [(sum(v), len(v)) for v in by.values()]
    rng = random.Random(seed)
    means = sorted(sum(s for s, _ in p) / sum(c for _, c in p)
                   for p in (rng.choices(cl, k=len(cl)) for _ in range(n_boot)))
    return means[int(n_boot * 0.05)], means[int(n_boot * 0.95)]


def describe(label, trades):
    """trades: (신호 날짜, 순수익률)"""
    if not trades:
        return f"      {label:26s} 없음"
    r = [t[1] for t in trades]
    lo, hi = ci(r, [t[0].year for t in trades])
    srt = sorted(r)
    return (f"      {label:26s} {len(r):3d}번 · 평균 {sum(r)/len(r)*100:+6.2f}% ({lo*100:+.2f}~{hi*100:+.2f}) · "
            f"가운데값 {srt[len(r)//2]*100:+6.2f}% · 이익 {sum(1 for x in r if x > 0)/len(r):.0%} · "
            f"가장 나빴던 한 번 {srt[0]*100:+.1f}% · 30만원 기준 {sum(r)/len(r)*300000:+,.0f}원")


summary = []
for under, uname in plan.UNDERLYING.items():
    u = series(under)
    dates = sorted(u)
    adj = [u[d][1] for d in dates]
    n = len(dates)
    r_u = [0.0] + [adj[i] / adj[i - 1] - 1 for i in range(1, n)]
    r5 = [None] * n
    for i in range(plan.LOOKBACK_DAYS, n):
        r5[i] = adj[i] / adj[i - plan.LOOKBACK_DAYS] - 1
    signal = [False] * n
    start = plan.LOOKBACK_DAYS + plan.HISTORY_DAYS
    for i in range(start, n):
        hist = sorted(r5[i - plan.HISTORY_DAYS: i])           # 오늘은 빼고 지난 252일
        cut = hist[int(len(hist) * plan.PERCENTILE)]
        signal[i] = r5[i] <= cut
    sma = [None] * n
    for i in range(plan.SMA_DAYS - 1, n):
        sma[i] = sum(adj[i - plan.SMA_DAYS + 1: i + 1]) / plan.SMA_DAYS
    print(f"\n{'=' * 110}\n{uname} ({under}) {dates[start]} ~ {dates[-1]} · 신호가 난 날 {sum(signal)}일 "
          f"(전체의 {sum(signal)/(n-start):.1%})")
    for lev in plan.LEVERAGE:
        if lev == 1:
            level = adj
            name = f"{under} 1배"
        else:
            real_tk = plan.REAL[(under, lev)]
            real = series(real_tk)
            level = [1.0]
            for i in range(1, n):
                d, p = dates[i], dates[i - 1]
                if d in real and p in real:
                    r = real[d][1] / real[p][1] - 1
                else:
                    r = lev * r_u[i] - (lev - 1) * rf_on(d) / 252 - plan.EXPENSE / 252
                level.append(level[-1] * (1 + r))
            name = f"{real_tk} {lev}배"
        for hold in plan.HOLD_DAYS:
            trades, busy_until = [], -1
            for i in range(start, n - hold - 1):
                if signal[i] and i > busy_until:
                    entry, exit_ = level[i + 1], level[i + 1 + hold]
                    net = exit_ * (1 - plan.COST_PER_SIDE) / (entry * (1 + plan.COST_PER_SIDE)) - 1
                    trades.append((dates[i], net, i))
                    busy_until = i + 1 + hold
            # 조건 없는 경우: 모든 날에 같은 방식으로 샀을 때
            base = [level[i + 1 + hold] * (1 - plan.COST_PER_SIDE) / (level[i + 1] * (1 + plan.COST_PER_SIDE)) - 1
                    for i in range(start, n - hold - 1)]
            base_mean = sum(base) / len(base)
            years = (dates[-1] - dates[start]).days / 365.25
            print(f"\n   [{name}, {hold}거래일 보유] 한 해 평균 {len(trades)/years:.1f}번 · "
                  f"아무 날에나 샀을 때 평균 {base_mean*100:+.2f}% (이익 {sum(1 for x in base if x > 0)/len(base):.0%})")
            t2 = [(d, r) for d, r, _ in trades]
            print(describe("드문 주에만 (전체)", t2))
            print(describe(f"  {plan.SPLIT_YEAR}년 전", [(d, r) for d, r in t2 if d.year < plan.SPLIT_YEAR]))
            print(describe(f"  {plan.SPLIT_YEAR}년부터", [(d, r) for d, r in t2 if d.year >= plan.SPLIT_YEAR]))
            print(describe(f"  VIX {plan.VIX_HIGH} 이상인 날", [(d, r) for d, r, _ in trades if vix.get(d, 0) >= plan.VIX_HIGH]))
            print(describe(f"  VIX {plan.VIX_HIGH} 미만인 날", [(d, r) for d, r, _ in trades if vix.get(d, 99) < plan.VIX_HIGH]))
            print(describe("  지수가 200일 평균 위", [(d, r) for d, r, i in trades if sma[i] and adj[i] > sma[i]]))
            print(describe("  지수가 200일 평균 아래", [(d, r) for d, r, i in trades if sma[i] and adj[i] <= sma[i]]))
            worst = sorted(trades, key=lambda t: t[1])[:3]
            print("      가장 나빴던 세 번: " + ", ".join(f"{d} {r*100:+.0f}%" for d, r, _ in worst))
            # 계좌로 보면: 신호 때만 전액 들고, 나머지는 현금(이자 0)
            eq, peak, mdd = 1.0, 1.0, 0.0
            for d, r, _ in trades:
                eq *= 1 + r
                peak = max(peak, eq)
                mdd = min(mdd, eq / peak - 1)
            lo, hi = ci([r for _, r in t2], [d.year for d, _ in t2])
            mean = sum(r for _, r in t2) / len(t2)
            print(f"      계좌로 보면 (거래 사이의 하락만 셈): 연 {(eq ** (1/years) - 1)*100:+.1f}% · 거래 끝 기준 가장 깊은 하락 {mdd*100:.0f}% · "
                  f"들고 있던 날 {len(trades)*hold/(n-start):.0%}")
            summary.append((name, hold, len(trades), mean, lo, hi, base_mean))

print(f"\n{'=' * 110}\n요약: 드문 주에만 샀을 때의 평균 − 아무 날에나 샀을 때의 평균")
better = 0
for name, hold, k, mean, lo, hi, base in summary:
    mark = "구간 전체가 '아무 날'보다 위" if lo > base else ""
    better += lo > base
    print(f"   {name:10s} {hold:2d}일  {k:3d}번  {mean*100:+6.2f}% ({lo*100:+.2f}~{hi*100:+.2f})  vs 아무 날 {base*100:+.2f}%  차이 {(mean-base)*100:+.2f}%p  {mark}")
print(f"   → {len(summary)}가지 중 운을 감안해도 '아무 날'보다 나은 것 {better}가지")
