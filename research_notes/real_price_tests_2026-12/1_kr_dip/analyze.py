"""실제 1분 가격으로 돌린 과거 시험을 뜯어 본다: 비용 전/후, 결과별, 종목별, 수수료 검산."""
from pathlib import Path
import sys
from collections import defaultdict
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from puddle_trader.backtest import engine, runner, metrics
from puddle_trader.config import AppConfig
from puddle_trader.costs import CostModel, krx_tick_size
from puddle_trader.db.database import connect
from puddle_trader.strategy.detector import DetectorParams

cfg = AppConfig.load()
conn = connect("data/tradebot.sqlite")
names = {r["id"]: r["name"] for r in conn.execute("select id, name from symbols")}
data, costs, groups = runner.load_data(conn, cfg.strategy.get("costs"))
det = DetectorParams.from_config(cfg.strategy)
ex = engine.ExitParams.from_config(cfg.strategy)
ses = engine.SessionParams.from_config(cfg.strategy)
lim = engine.LimitParams.from_config(cfg.risk, cfg.strategy)
mf = runner.guard_filter(data, cfg.strategy)
res = runner.run_single(data, costs, groups, det, ex, ses, lim, mf)
AMOUNT = 300_000
pct = lambda x: f"{x * 100:+.3f}%"
for group, g in res["groups"].items():
    tr = g["trades"]
    n = len(tr)
    print(f"\n===== {group}: 거래 {n}번 =====")
    gross = sum(t.gross_rate for t in tr) / n
    net = sum(t.net_rate for t in tr) / n
    slip = sum((krx_tick_size(t.entry_price, group) / t.entry_price)
               + (krx_tick_size(t.exit_price, group) / t.exit_price if t.result != "WIN" else 0)
               for t in tr) / n
    print(f"가격만 본 평균(한 칸 불리함도 빼기 전, 어림): {pct(gross + slip)}")
    print(f"  − 한 칸씩 불리한 체결(어림): {pct(-slip)}  → 체결가 기준 {pct(gross)}")
    print(f"  − 수수료·거래세: {pct(net - gross)}  → 최종 {pct(net)}  (30만원 기준 한 번에 {net * AMOUNT:+,.0f}원)")
    by = defaultdict(list)
    for t in tr:
        by[t.result].append(t)
    for k, v in sorted(by.items()):
        print(f"  {k:8s} {len(v):3d}번  체결가 기준 평균 {pct(sum(t.gross_rate for t in v)/len(v))}  최종 {pct(sum(t.net_rate for t in v)/len(v))}")
    days = sorted({t.entry_time[:10] for t in tr})
    print(f"  거래한 날 {len(days)}일, 이익으로 끝난 날 {sum(1 for d in days if sum(t.net_rate for t in tr if t.entry_time[:10]==d) > 0)}일")
    per = defaultdict(list)
    for t in tr:
        per[t.symbol_id].append(t)
    for sid, v in sorted(per.items(), key=lambda kv: -len(kv[1])):
        px = v[-1].entry_price
        print(f"    {names[sid]:14s} {len(v):3d}번  최종 평균 {pct(sum(t.net_rate for t in v)/len(v))}  이익 {sum(1 for t in v if t.net_rate>0)}번"
              f"  한 칸 {krx_tick_size(px, group)/px*100:.2f}%  {'(한 주가 30만원 넘음)' if px > AMOUNT else ''}")
    aff = [t for t in tr if t.entry_price <= AMOUNT]
    if len(aff) != n and aff:
        print(f"  한 주가 30만원 이하인 종목만: {len(aff)}번, 최종 평균 {pct(sum(t.net_rate for t in aff)/len(aff))}")

# 수수료 검산: 실제 거래 한 건을 손으로 계산
t = res["groups"]["STOCK"]["trades"][0]
c = costs[t.symbol_id]
qty = int(AMOUNT // t.entry_price) or 1
buy, sell = t.entry_price * qty, t.exit_price * qty
fee = (buy + sell) * c.commission_rate
tax = sell * c.sell_tax_rate
print(f"\n[검산] {names[t.symbol_id]} {t.entry_time[:16]} {t.result}: {t.entry_price:,.0f}원에 {qty}주 → {t.exit_price:,.0f}원")
print(f"  가격 차이 {sell-buy:+,.0f}원, 수수료 {fee:,.0f}원(산 금액+판 금액의 0.015%), 거래세 {tax:,.0f}원(판 금액의 0.20%)")
print(f"  손으로 계산한 합계 {sell-buy-fee-tax:+,.0f}원 / 프로그램의 값 {t.net_rate*buy*(1+c.commission_rate):+,.0f}원")

# 신호 자체에 힘이 있는가: 신호 다음 봉 시가에 사서 N분 뒤 종가 (목표·손절 없이, 비용 없이)
print("\n[신호 뒤 가격] 신호 다음 봉 시가 → N분 뒤 종가, 비용·목표·손절 없이")
for group in ("STOCK", "ETF"):
    rows = defaultdict(list)
    for sid, by_day in data.items():
        if groups[sid] != group:
            continue
        for day, bars in by_day.items():
            for i, _sig in engine.day_signals(bars, det):
                if i + 1 >= len(bars):
                    continue
                entry = bars[i + 1].open
                for n in (5, 15, 30):
                    if i + 1 + n < len(bars):
                        rows[n].append(bars[i + 1 + n].close / entry - 1)
    print(f"  {group}: " + " · ".join(f"{n}분 뒤 평균 {pct(sum(v)/len(v))} (오른 비율 {sum(1 for x in v if x>0)/len(v):.0%}, 신호 {len(v)}번)" for n, v in sorted(rows.items())))
