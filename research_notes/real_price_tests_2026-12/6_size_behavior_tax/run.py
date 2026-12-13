"""plan.py 의 세 가지. 사용: python3 run.py <4번 시험의 raw 폴더>"""
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plan

T = Path(__file__).resolve().parents[1] / "4_trend_200d"
sys.path.insert(0, str(T))
import plan as _p  # noqa: F401  (아래에서 trend 의 상수를 직접 적는다)

RAW = Path(sys.argv[1])
SMA, EXPENSE, SWITCH = 200, 0.0095, 0.0015
PUBLISHED = date(2016, 3, 3)


def series(tk):
    raw = json.loads((RAW / f"{tk}.json").read_text())
    return {datetime.fromtimestamp(int(ts), timezone.utc).date(): v
            for ts, v in sorted(raw.items(), key=lambda kv: int(kv[0]))}


irx = {d: v[0] for d, v in series("IRX").items()}
u = series("QQQ")
dates = sorted(u)
adj = [u[d][1] for d in dates]
n = len(dates)
r_u = [0.0] + [adj[i] / adj[i - 1] - 1 for i in range(1, n)]
above = [None] * n
for i in range(SMA - 1, n):
    above[i] = adj[i] > sum(adj[i - SMA + 1: i + 1]) / SMA
start = SMA + 1
hold = [False] * n
for i in range(start, n):
    hold[i] = bool(above[i - 2])


def lev_returns(tk, lev):
    real, out, rf = series(tk), [], 0.0
    for i, d in enumerate(dates):
        if irx.get(d) is not None:
            rf = irx[d] / 100
        if i and d in real and dates[i - 1] in real:
            out.append(real[d][1] / real[dates[i - 1]][1] - 1)
        else:
            out.append(lev * r_u[i] - (lev - 1) * rf / 252 - EXPENSE / 252)
    return out


def stat(ds, rets):
    eq, peak, mdd = 1.0, 1.0, 0.0
    for r in rets:
        eq *= 1 + r
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1)
    years = (ds[-1] - ds[0]).days / 365.25
    return (eq ** (1 / years) - 1 if eq > 0 else -1), mdd, eq


def rule_returns(r_l):
    out = []
    for i in range(start, n):
        r = r_l[i] if hold[i] else 0.0
        if hold[i] != hold[i - 1]:
            r -= SWITCH
        out.append(r)
    return out


for tk, lev in (("QLD", 2), ("TQQQ", 3)):
    r_l = lev_returns(tk, lev)
    strat = rule_returns(r_l)
    ds = dates[start:]
    print(f"\n{'=' * 100}\n나스닥100 {lev}배 ({tk}) + 200일 규칙")
    for title, lo in (("전체 (2000-10~, 2000년·2008년 포함, ETF 가 없던 때는 계산값)", ds[0]),
                      ("규칙 공개 뒤 (2016-03~)", PUBLISHED)):
        idx = [k for k, d in enumerate(ds) if d >= lo]
        dd = [ds[k] for k in idx]
        rr = [strat[k] for k in idx]
        print(f"\n [{title}]")
        print("  (가) 얼마나 넣는가")
        for w in plan.WEIGHTS:
            c, m, e = stat(dd, [w * x for x in rr])
            print(f"      계좌의 {w:4.0%}  연 {c*100:+5.1f}% · 가장 깊은 하락 {m*100:6.1f}% · 1,000만원이 {e*1000:,.0f}만원")
        # (나) 겁나서 떠나는 사람
        eq, peak, out_of, rets_p, left = 1.0, 1.0, False, [], 0
        for k in idx:
            i = start + k
            if out_of:
                rets_p.append(0.0)
                if adj[i - 1] >= max(adj[max(0, i - 1 - plan.RETURN_HIGH_DAYS): i]):
                    out_of, peak = False, eq
                continue
            eq *= 1 + strat[k]
            rets_p.append(strat[k])
            peak = max(peak, eq)
            if eq / peak - 1 <= -plan.PANIC_DRAWDOWN:
                out_of, left = True, left + 1
        c0, m0, e0 = stat(dd, rr)
        c1, m1, e1 = stat(dd, rets_p)
        print("  (나) 규칙을 끝까지 지키는가")
        print(f"      끝까지 지킨 사람      연 {c0*100:+5.1f}% · 가장 깊은 하락 {m0*100:6.1f}% · 1,000만원이 {e0*1000:,.0f}만원")
        print(f"      −30%에서 떠난 사람    연 {c1*100:+5.1f}% · 가장 깊은 하락 {m1*100:6.1f}% · 1,000만원이 {e1*1000:,.0f}만원 · 떠난 횟수 {left}번")
        # (다) 세금
        print("  (다) 세금")
        for amount in plan.START_AMOUNTS:
            for label in ("세금 없음", "미국 상장 (22%, 250만원 공제, 손익 합산)", "국내 상장 가정 (팔 때마다 15.4%)"):
                acct, basis, in_pos, realized, year = float(amount), None, False, 0.0, dd[0].year
                paid = 0.0
                for k in idx:
                    i, d = start + k, ds[k]
                    if d.year != year:
                        if label.startswith("미국"):
                            tax = max(0.0, realized - plan.US_DEDUCTION) * plan.US_TAX
                            acct -= tax
                            paid += tax
                            if in_pos:
                                basis -= 0            # 보유 중인 것의 취득가는 그대로
                        realized, year = 0.0, d.year
                    now_in = hold[i]
                    if now_in and not in_pos:
                        basis = acct
                    acct *= 1 + strat[k]
                    if in_pos and not now_in:
                        gain = acct - basis
                        if label.startswith("미국"):
                            realized += gain
                        elif label.startswith("국내") and gain > 0:
                            tax = gain * plan.KR_TAX
                            acct -= tax
                            paid += tax
                    in_pos = now_in
                years = (dd[-1] - dd[0]).days / 365.25
                print(f"      시작 {amount/10000:,.0f}만원 · {label:34s} 연 {((acct/amount) ** (1/years) - 1)*100:+5.1f}% · "
                      f"끝 {acct/10000:,.0f}만원 · 낸 세금 {paid/10000:,.0f}만원")
