import json, subprocess, sys, time
from pathlib import Path
out = Path(sys.argv[1])
for tk in ["SPY", "QQQ", "SOXX", "TQQQ", "SPXL", "SOXL", "QLD", "SSO", "USD", "%5EIRX"]:
    dest = out / f"{tk.replace('%5E', '')}.json"
    if dest.exists():
        continue
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{tk}?interval=1d&period1=0&period2={int(time.time())}"
    res = subprocess.run(["curl", "-sS", "-m", "60", "-A", "Mozilla/5.0", url], capture_output=True, text=True)
    r = json.loads(res.stdout)["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    adj = (r["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q["close"]
    rows = {ts: [q["close"][i], adj[i]] for i, ts in enumerate(r["timestamp"]) if q["close"][i] is not None}
    dest.write_text(json.dumps(rows))
    print(tk, len(rows), flush=True)
    time.sleep(1)
