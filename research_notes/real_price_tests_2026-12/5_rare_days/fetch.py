"""4번 시험의 일별 가격에 VIX 를 더 받는다. 사용: python3 fetch.py <4번에서 받은 raw 폴더>"""
import json
import subprocess
import sys
import time
from pathlib import Path

out = Path(sys.argv[1])
url = f"https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX?interval=1d&period1=0&period2={int(time.time())}"
res = subprocess.run(["curl", "-sS", "-m", "60", "-A", "Mozilla/5.0", url], capture_output=True, text=True)
r = json.loads(res.stdout)["chart"]["result"][0]
q = r["indicators"]["quote"][0]
rows = {ts: [q["close"][i], q["close"][i]] for i, ts in enumerate(r["timestamp"]) if q["close"][i] is not None}
(out / "VIX.json").write_text(json.dumps(rows))
print("VIX", len(rows))
