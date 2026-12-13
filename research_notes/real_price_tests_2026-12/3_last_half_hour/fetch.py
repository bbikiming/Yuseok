import json, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from plan import US, CRYPTO
out = Path(sys.argv[1])
for tk in list(US) + list(CRYPTO) + ["SPY", "QQQ"]:
    dest = out / f"{tk}.json"
    if dest.exists():
        continue
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{tk}?interval=60m&range=730d"
    result = None
    for attempt in range(4):
        res = subprocess.run(["curl", "-sS", "-m", "40", "-A", "Mozilla/5.0", url], capture_output=True, text=True)
        try:
            result = json.loads(res.stdout)["chart"]["result"]
            if result:
                break
        except Exception:
            pass
        time.sleep(5 * (attempt + 1))
    if not result:
        print("실패", tk, (res.stdout or res.stderr)[:150]); continue
    r = result[0]; q = r["indicators"]["quote"][0]
    bars = {ts: [q["open"][i], q["high"][i], q["low"][i], q["close"][i], q["volume"][i] or 0]
            for i, ts in enumerate(r.get("timestamp") or []) if q["close"][i] is not None}
    dest.write_text(json.dumps(bars))
    print(tk, len(bars), flush=True)
    time.sleep(1)
