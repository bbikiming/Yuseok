import json, sys
from datetime import datetime, timedelta, timezone, time as dtime
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
sys.path.insert(0, str(Path(__file__).parent))
from fetch_names import STOCKS, ETFS
from puddle_trader.db import init_db
from puddle_trader.db import repository as repo
from puddle_trader.db.database import connect

raw, db = Path(sys.argv[1]), sys.argv[2]
KST = timezone(timedelta(hours=9))
init_db(db)
conn = connect(db)
for code, name in {**STOCKS, **ETFS}.items():
    kind = "ETF" if code in ETFS else "STOCK"
    sid = repo.ensure_symbol(conn, "KR", code, name, kind)
    data = json.loads((raw / f"{code}.json").read_text())
    rows = []
    for ts, (o, h, l, c, v) in sorted((int(k), v) for k, v in data.items()):
        t = datetime.fromtimestamp(ts, KST)
        if not (dtime(9, 0) <= t.time() < dtime(15, 0)) or t.second:
            continue                      # 야후는 14:59 까지만 준다. 15:00 의 '현재가' 표시는 뺀다
        rows.append({"timestamp": t.isoformat(), "openPrice": o, "highPrice": h, "lowPrice": l,
                     "closePrice": c, "volume": v})
    n = repo.upsert_candles(conn, sid, "1m", rows)
    days = len({r["timestamp"][:10] for r in rows})
    print(f"{code} {name} {kind} bars={n} days={days} last={rows[-1]['closePrice']:.0f}")
conn.commit(); conn.close()
