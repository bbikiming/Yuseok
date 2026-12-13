"""야후 파이낸스에서 국내 종목의 1분 가격(최근 약 30일)을 받아 raw/ 에 JSON 으로 둔다.

종목 목록은 결과를 보기 전에 정했다: 시가총액·거래대금이 큰 일반 주식 20개와
레버리지·인버스가 아닌 ETF 7개.
"""
import json, subprocess, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path

STOCKS = {
    "005930": "삼성전자", "000660": "SK하이닉스", "373220": "LG에너지솔루션", "005380": "현대차",
    "000270": "기아", "035420": "NAVER", "035720": "카카오", "068270": "셀트리온",
    "005490": "POSCO홀딩스", "105560": "KB금융", "055550": "신한지주", "012330": "현대모비스",
    "051910": "LG화학", "006400": "삼성SDI", "207940": "삼성바이오로직스", "028260": "삼성물산",
    "066570": "LG전자", "034020": "두산에너빌리티", "042660": "한화오션",
    "012450": "한화에어로스페이스",
}
ETFS = {
    "069500": "KODEX 200", "102110": "TIGER 200", "229200": "KODEX 코스닥150",
    "091160": "KODEX 반도체", "305720": "KODEX 2차전지산업", "133690": "TIGER 미국나스닥100",
    "360750": "TIGER 미국S&P500",
}
out = Path(sys.argv[1])
now = datetime.now(timezone.utc)
start = now - timedelta(days=29, hours=12)
for code in list(STOCKS) + list(ETFS):
    dest = out / f"{code}.json"
    if dest.exists():
        continue
    merged = {}
    t0 = start
    while t0 < now:
        t1 = min(t0 + timedelta(days=7), now)
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.KS?interval=1m"
               f"&period1={int(t0.timestamp())}&period2={int(t1.timestamp())}")
        for attempt in range(4):
            res = subprocess.run(["curl", "-sS", "-m", "30", "-A", "Mozilla/5.0", url],
                                 capture_output=True, text=True)
            try:
                data = json.loads(res.stdout)
                result = data["chart"]["result"]
                break
            except Exception:
                result = None
                time.sleep(5 * (attempt + 1))
        if result:
            r = result[0]
            q = r["indicators"]["quote"][0]
            for i, ts in enumerate(r.get("timestamp") or []):
                if q["close"][i] is None:
                    continue
                merged[ts] = [q["open"][i], q["high"][i], q["low"][i], q["close"][i],
                              q["volume"][i] or 0]
        else:
            print("  실패", code, t0.date(), (res.stdout or res.stderr)[:120], flush=True)
        t0 = t1
        time.sleep(0.8)
    dest.write_text(json.dumps(merged))
    print(code, len(merged), flush=True)
