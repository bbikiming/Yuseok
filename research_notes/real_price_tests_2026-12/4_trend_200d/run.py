"""200일 평균 규칙으로 배수 ETF 를 들었다 놓았다 하면 (plan.py 의 규칙 그대로)."""
import json, sys
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import plan

RAW = Path(sys.argv[1])


def series(tk):
    raw = json.loads((RAW / f"{tk}.json").read_text())
    return {datetime.fromtimestamp(int(ts), timezone.utc).date(): v for ts, v in sorted(raw.items(), key=lambda kv: int(kv[0]))}


irx = {d: v[0] for d, v in series("IRX").items()}


def rf_on(d, last=[0.0]):
    if d in irx and irx[d] is not None:
        last[0] = irx[d] / 100
    return last[0]


def stats(dates, rets):
    eq, peak, mdd = 1.0, 1.0, 0.0
    by_year = {}
    for d, r in zip(dates, rets):
        eq *= 1 + r
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1)
        by_year[d.year] = by_year.get(d.year, 1.0) * (1 + r)
    years = (dates[-1] - dates[0]).days / 365.25
    cagr = eq ** (1 / years) - 1 if eq > 0 else -1
    worst = min(by_year.items(), key=lambda kv: kv[1])
    return cagr, mdd, worst, eq


def show(label, dates, rets, extra=""):
    cagr, mdd, worst, eq = stats(dates, rets)
    print(f"      {label:30s} 연 {cagr*100:+6.1f}% · 가장 깊은 하락 {mdd*100:6.1f}% · 가장 나빴던 해 {worst[0]} {((worst[1]-1)*100):+.0f}% · 1원이 {eq:,.1f}원 {extra}")


for under, uname in plan.UNDERLYING.items():
    u = series(under)
    dates = sorted(u)
    adj = [u[d][1] for d in dates]
    r_u = [0.0] + [adj[i] / adj[i - 1] - 1 for i in range(1, len(dates))]
    # 신호: 종가(수정)가 200일 평균 위. t일 종가로 판단 → t+1일 종가에 실행 → t+2일 수익부터 반영
    above = [None] * len(dates)
    for i in range(plan.SMA_DAYS - 1, len(dates)):
        above[i] = adj[i] > sum(adj[i - plan.SMA_DAYS + 1: i + 1]) / plan.SMA_DAYS
    for lev in plan.LEVERAGE:
        real_tk = plan.REAL[(under, lev)]
        real = series(real_tk)
        r_l = []
        for i, d in enumerate(dates):
            if i and d in real and dates[i - 1] in real:
                r_l.append(real[d][1] / real[dates[i - 1]][1] - 1)             # 실제 배수 ETF
            else:
                r_l.append(lev * r_u[i] - (lev - 1) * rf_on(d) / 252 - plan.EXPENSE / 252)   # 만들기 전: 계산
        start = plan.SMA_DAYS + 1
        hold = [False] * len(dates)
        for i in range(start, len(dates)):
            hold[i] = bool(above[i - 2])        # i 일의 수익을 받으려면 i-1 종가에 들고 있어야 하고, 그 결정은 i-2 종가
        strat, switches = [], 0
        for i in range(start, len(dates)):
            r = r_l[i] if hold[i] else 0.0
            if hold[i] != hold[i - 1]:
                switches += 1
                r -= plan.SWITCH_COST
            strat.append(r)
        ds = dates[start:]
        print(f"\n{uname} {lev}배 ({real_tk}, 실제 ETF 는 {min(real)} 부터, 그 전은 계산값)")
        for title, lo, hi in (("전체", ds[0], ds[-1]),
                              ("규칙 공개 전", ds[0], datetime.strptime(plan.PUBLISHED, "%Y-%m-%d").date()),
                              ("규칙 공개 뒤 (2016-03~)", datetime.strptime(plan.PUBLISHED, "%Y-%m-%d").date(), ds[-1])):
            idx = [k for k, d in enumerate(ds) if lo <= d <= hi]
            if len(idx) < 300:
                continue
            dd = [ds[k] for k in idx]
            print(f"   [{title}] {dd[0]} ~ {dd[-1]}")
            n_sw = sum(1 for k in idx if k and hold[start + k] != hold[start + k - 1])
            in_mkt = sum(1 for k in idx if hold[start + k]) / len(idx)
            show("200일 규칙 + 배수 ETF", dd, [strat[k] for k in idx], f"· 갈아탄 횟수 {n_sw}번(연 {n_sw/((dd[-1]-dd[0]).days/365.25):.1f}번) · 들고 있던 날 {in_mkt:.0%}")
            show("배수 ETF 를 그냥 계속 보유", dd, [r_l[start + k] for k in idx])
            show(f"{under} 1배를 그냥 계속 보유", dd, [r_u[start + k] for k in idx])
