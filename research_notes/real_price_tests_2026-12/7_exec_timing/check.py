"""설계 확인용: 신호 다음 날 '종가'가 아니라 '시가'에 사고팔아도 결과가 비슷한가 (규칙은 그대로)."""
import json, subprocess, time
from datetime import datetime, timezone
from pathlib import Path
RAW = Path("raw"); RAW.mkdir(exist_ok=True)

def load(tk):
    f = RAW / f"{tk}.json"
    if not f.exists():
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{tk.replace('^','%5E')}?interval=1d&period1=0&period2={int(time.time())}"
        r = json.loads(subprocess.run(["curl","-sS","-m","60","-A","Mozilla/5.0",url],capture_output=True,text=True).stdout)["chart"]["result"][0]
        q = r["indicators"]["quote"][0]; adj = (r["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q["close"]
        f.write_text(json.dumps([[ts,q["open"][i],q["close"][i],adj[i]] for i,ts in enumerate(r["timestamp"]) if q["close"][i] and q["open"][i] and adj[i]])); time.sleep(1)
    rows = json.loads(f.read_text())
    return [(datetime.fromtimestamp(ts,timezone.utc).date(), o*a/c, a) for ts,o,c,a in rows]   # 날짜, 수정 시가, 수정 종가

vix = {datetime.fromtimestamp(ts,timezone.utc).date(): c for ts,o,c,a in json.loads((RAW/"VIX.json").read_text())} if (RAW/"VIX.json").exists() else None
if vix is None:
    load("^VIX"); (RAW/"^VIX.json").rename(RAW/"VIX.json")
    vix = {datetime.fromtimestamp(ts,timezone.utc).date(): c for ts,o,c,a in json.loads((RAW/"VIX.json").read_text())}
q = load("QQQ"); qd = [r[0] for r in q]; qc = [r[2] for r in q]
C = 0.0015
def stats(eqs, d0, d1):
    peak, mdd = eqs[0], 0.0
    for e in eqs:
        peak = max(peak, e); mdd = min(mdd, e/peak-1)
    return (eqs[-1]/eqs[0]) ** (365.25/(d1-d0).days) - 1, mdd
for tk in ("QQQ", "QLD", "TQQQ"):
    v = {r[0]: r for r in load(tk)}
    days = [d for d in qd if d in v and qd.index(d) >= 201]
    idx = {d: i for i, d in enumerate(qd)}
    above = {d: qc[idx[d]] > sum(qc[idx[d]-199: idx[d]+1]) / 200 for d in days}
    print(f"\n{tk} ({days[0]} ~ {days[-1]})")
    for mode in ("종가", "시가"):
        # 추세 규칙: t일 종가로 판단 → t+1일 (종가|시가)에 실행
        eq, shares, cash, held, eqs, sw = 1.0, 0.0, 1.0, False, [], 0
        for k in range(1, len(days)):
            d, p = days[k], days[k-1]
            want = above[p]                       # 어제 종가의 판단을 오늘 실행
            px = v[d][2] if mode == "종가" else v[d][1]
            if want != held:
                if want: shares, cash = cash * (1 - C) / px, 0.0
                else: cash, shares = shares * px * (1 - C), 0.0
                held, sw = want, sw + 1
            eqs.append(cash + shares * v[d][2])
        cagr, mdd = stats(eqs, days[1], days[-1])
        # 공포 주간: 5일 수익률 하위 2% + VIX>=30 → 다음 날 (종가|시가)에 사서 5거래일 뒤 같은 시점에 판다
        tr, busy = [], -1
        for k in range(260, len(days) - 7):
            d = days[k]; i = idx[d]
            r5 = qc[i] / qc[i-5] - 1
            hist = sorted(qc[j] / qc[j-5] - 1 for j in range(i-252, i))
            if r5 <= hist[5] and vix.get(d, 0) >= 30 and k > busy:
                a, b = v[days[k+1]], v[days[k+6]]
                pe, px = (a[2], b[2]) if mode == "종가" else (a[1], b[1])
                tr.append(px * (1 - C) / (pe * (1 + C)) - 1); busy = k + 6
        print(f"   다음 날 {mode}에 실행 · 추세 규칙: 연 {cagr*100:+.1f}%, 가장 깊은 하락 {mdd*100:.0f}%, 갈아탄 횟수 {sw} · "
              f"공포 주간: {len(tr)}번, 평균 {sum(tr)/len(tr)*100:+.2f}%, 이익 {sum(1 for x in tr if x>0)/len(tr):.0%}, 최악 {min(tr)*100:+.0f}%")
