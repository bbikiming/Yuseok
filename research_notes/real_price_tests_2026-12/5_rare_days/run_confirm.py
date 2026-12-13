"""plan_confirm.py 의 확인 시험. 사용: python3 run_confirm.py <raw 폴더>  (없는 가격은 받아 온다)"""
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import plan
import plan_confirm
from run import ci, vix   # 같은 계산 함수와 VIX 를 쓴다 (run.py 가 먼저 한 번 돈다)

RAW = Path(sys.argv[1])


def load(tk):
    dest = RAW / f"{tk}.json"
    if not dest.exists():
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{tk}?interval=1d&period1=0&period2={int(time.time())}"
        res = subprocess.run(["curl", "-sS", "-m", "60", "-A", "Mozilla/5.0", url], capture_output=True, text=True)
        r = json.loads(res.stdout)["chart"]["result"][0]
        q = r["indicators"]["quote"][0]
        adj = (r["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q["close"]
        dest.write_text(json.dumps({ts: [q["close"][i], adj[i]] for i, ts in enumerate(r["timestamp"])
                                    if q["close"][i] is not None and adj[i] is not None}))
        time.sleep(1)
    raw = json.loads(dest.read_text())
    return {datetime.fromtimestamp(int(ts), timezone.utc).date(): v[1]
            for ts, v in sorted(raw.items(), key=lambda kv: int(kv[0]))}


def last_vix(d):
    """그날의 VIX. 한국 장은 미국보다 먼저 닫히므로 한국 종목은 전날의 VIX 를 쓴다 (호출부에서 처리)."""
    return vix.get(d)


print("\n" + "=" * 110 + "\n확인 시험: 앞에서 보지 않은 시장에 같은 규칙을 한 번만")
pooled, wins = [], 0
c = plan.COST_PER_SIDE
vix_days = sorted(vix)
for tk, name in plan_confirm.MARKETS.items():
    s = load(tk)
    dates = sorted(s)
    px = [s[d] for d in dates]
    n = len(dates)
    hold, look, hist_n = 5, plan.LOOKBACK_DAYS, plan.HISTORY_DAYS
    korean = tk.endswith(".KS")
    trades, busy = [], -1
    base = [px[i + 1 + hold] * (1 - c) / (px[i + 1] * (1 + c)) - 1 for i in range(look + hist_n, n - hold - 1)]
    for i in range(look + hist_n, n - hold - 1):
        r5 = px[i] / px[i - look] - 1
        hist = sorted(px[j] / px[j - look] - 1 for j in range(i - hist_n, i))
        if r5 > hist[int(len(hist) * plan.PERCENTILE)] or i <= busy:
            continue
        d = dates[i]
        if korean:      # 그날 한국 장이 닫힐 때 알 수 있는 것은 전날 미국 장의 VIX 다
            prev = [v for v in vix_days if v < d]
            level = vix.get(prev[-1]) if prev else None
        else:
            level = last_vix(d)
        if level is None or level < plan.VIX_HIGH:
            continue
        trades.append((d, px[i + 1 + hold] * (1 - c) / (px[i + 1] * (1 + c)) - 1))
        busy = i + 1 + hold
    if not trades:
        print(f"   {name:16s} 신호 없음")
        continue
    r = [t[1] for t in trades]
    lo, hi = ci(r, [t[0].year for t in trades])
    b = sum(base) / len(base)
    mean = sum(r) / len(r)
    wins += mean > b
    pooled += trades
    print(f"   {name:16s} {dates[look + hist_n]}~ · {len(r):2d}번 · 평균 {mean*100:+.2f}% ({lo*100:+.2f}~{hi*100:+.2f}) · "
          f"이익 {sum(1 for x in r if x > 0)/len(r):.0%} · 가장 나빴던 한 번 {min(r)*100:+.1f}% · 아무 날 {b*100:+.2f}% · "
          f"{'더 나음' if mean > b else '더 나쁨'}")
r = [t[1] for t in pooled]
lo, hi = ci(r, [t[0].year for t in pooled])
print(f"\n   모두 합쳐: {len(r)}번 ({len({t[0].year for t in pooled})}개 해) · 평균 {sum(r)/len(r)*100:+.2f}% ({lo*100:+.2f}~{hi*100:+.2f}) · "
      f"이익 {sum(1 for x in r if x > 0)/len(r):.0%}")
by_year = {}
for d, x in pooled:
    by_year.setdefault(d.year, []).append(x)
print("   해마다: " + ", ".join(f"{y} {sum(v)/len(v)*100:+.1f}%({len(v)})" for y, v in sorted(by_year.items())))
ok = wins >= 6 and lo > 0
print(f"   미리 정한 판정: '아무 날'보다 나은 시장 {wins}/{len(plan_confirm.MARKETS)}개, 합친 구간 하한 {lo*100:+.2f}% → "
      f"{'다른 시장에서도 확인됨' if ok else '확인되지 않음'}")
