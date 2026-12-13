"""마지막 30분 모멘텀을 우리 종목·우리 비용으로 (plan.py 의 규칙 그대로)."""
import json, sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
sys.path.insert(0, str(Path(__file__).parent))
import plan
from puddle_trader.backtest.metrics import bootstrap_mean_ci

NY = ZoneInfo("America/New_York")
RAW = Path(sys.argv[1])


def days_of(tk):
    raw = json.loads((RAW / f"{tk}.json").read_text())
    by = defaultdict(dict)
    for ts, row in raw.items():
        t = datetime.fromtimestamp(int(ts), NY)
        by[t.date()][t.strftime("%H:%M")] = row
    out = []
    prev_close = None
    for d in sorted(by):
        bars = by[d]
        last = bars.get("15:30")
        if last and "09:30" in bars and prev_close:
            out.append((d, prev_close, last[0], last[3]))      # 날짜, 전날 종가, 15:30 가격, 종가
        if last:
            prev_close = last[3]
        else:
            prev_close = None          # 반일장 등: 다음 날은 건너뛴다
    return out


def net(entry, exit_):
    buy, sell = entry + plan.TICK, exit_ - plan.TICK
    return sell * (1 - plan.COMMISSION - plan.SELL_FEE) / (buy * (1 + plan.COMMISSION)) - 1


def line(label, rows):
    """rows: (날짜, 총수익률, 순수익률)"""
    if not rows:
        return f"   {label:34s} 거래 없음"
    g = [r[1] for r in rows]; n = [r[2] for r in rows]; d = [r[0] for r in rows]
    lo, hi = bootstrap_mean_ci(n, groups=d)
    glo, ghi = bootstrap_mean_ci(g, groups=d)
    return (f"   {label:34s} {len(rows):5d}번 · 비용 전 {sum(g)/len(g)*100:+.3f}% ({glo*100:+.3f}~{ghi*100:+.3f}) · "
            f"오른 비율 {sum(1 for x in g if x > 0)/len(g):.0%} · 비용 뒤 {sum(n)/len(n)*100:+.3f}% "
            f"({lo*100:+.3f}~{hi*100:+.3f}) · 30만원 기준 {sum(n)/len(n)*300000:+,.0f}원")


for title, names in (("미국 지수 2배·3배", plan.US), ("미국 코인 2배", plan.CRYPTO)):
    m1, m2, down, every = [], [], [], []
    per = {}
    for tk, lev in names.items():
        rows = days_of(tk)
        mine = []
        for d, pc, p1530, close in rows:
            r_day = p1530 / pc - 1
            gross, n_ = close / p1530 - 1, net(p1530, close)
            every.append((d, gross, n_))
            if r_day > 0:
                m1.append((d, gross, n_)); mine.append((d, gross, n_))
                if r_day >= plan.BIG_MOVE_PER_LEVERAGE * lev:
                    m2.append((d, gross, n_))
            elif r_day < 0:
                down.append((d, gross, n_))
        per[tk] = (rows, mine)
    all_days = sorted({d for rows, _ in per.values() for d, *_ in rows})
    print(f"\n{'=' * 100}\n{title}: {len(names)}개 종목, {all_days[0]} ~ {all_days[-1]} ({len(all_days)}거래일)")
    print(line("M1 그날 오른 날, 마지막 30분 매수", m1))
    print(line("M2 그날 크게 오른 날만", m2))
    print(line("(참고) 그날 내린 날의 마지막 30분", down))
    print(line("(참고) 조건 없이 매일", every))
    mid = all_days[len(all_days) // 2]
    print(line(f"M1 앞 절반 (~{mid})", [r for r in m1 if r[0] <= mid]))
    print(line(f"M1 뒤 절반", [r for r in m1 if r[0] > mid]))
    print(line(f"M2 앞 절반", [r for r in m2 if r[0] <= mid]))
    print(line(f"M2 뒤 절반", [r for r in m2 if r[0] > mid]))
    for tk, (rows, mine) in per.items():
        print(line(f"  M1 {tk} ({names[tk]}배, {len(rows)}일)", mine))
