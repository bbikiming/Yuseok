import json, subprocess, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from plan import US, CRYPTO, KR

out = Path(sys.argv[1])
now = datetime.now(timezone.utc)
start = now - timedelta(days=29, hours=12)
tickers = list(US) + list(CRYPTO) + [c + ".KS" for c in KR] + ["SPY", "069500.KS"]
for tk in tickers:
    dest = out / f"{tk}.json"
    if dest.exists():
        continue
    merged, meta = {}, {}
    t0 = start
    while t0 < now:
        t1 = min(t0 + timedelta(days=7), now)
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{tk}?interval=1m"
               f"&period1={int(t0.timestamp())}&period2={int(t1.timestamp())}")
        result = None
        for attempt in range(4):
            res = subprocess.run(["curl", "-sS", "-m", "30", "-A", "Mozilla/5.0", url],
                                 capture_output=True, text=True)
            try:
                result = json.loads(res.stdout)["chart"]["result"]
                if result:
                    break
            except Exception:
                pass
            time.sleep(5 * (attempt + 1))
        if result:
            r = result[0]
            meta = {k: r["meta"].get(k) for k in ("longName", "shortName", "exchangeTimezoneName",
                                                  "instrumentType", "currency")}
            q = r["indicators"]["quote"][0]
            for i, ts in enumerate(r.get("timestamp") or []):
                if q["close"][i] is None:
                    continue
                merged[ts] = [q["open"][i], q["high"][i], q["low"][i], q["close"][i],
                              q["volume"][i] or 0]
        else:
            print("  실패", tk, t0.date(), (res.stdout or res.stderr)[:100], flush=True)
        t0 = t1
        time.sleep(0.8)
    dest.write_text(json.dumps({"meta": meta, "bars": merged}))
    print(tk, len(merged), meta.get("longName") or meta.get("shortName"), meta.get("instrumentType"), flush=True)
