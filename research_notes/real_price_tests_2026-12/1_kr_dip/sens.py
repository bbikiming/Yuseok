"""비용 가정을 바꿔 가며 같은 과거 시험을 돌린다: 어디까지 유리하게 봐도 남는가."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from puddle_trader.backtest import engine, runner
from puddle_trader.config import AppConfig
from puddle_trader.db.database import connect
from puddle_trader.strategy.detector import DetectorParams

cfg = AppConfig.load()
conn = connect("data/tradebot.sqlite")
det = DetectorParams.from_config(cfg.strategy)
ex = engine.ExitParams.from_config(cfg.strategy)
ses = engine.SessionParams.from_config(cfg.strategy)
lim = engine.LimitParams.from_config(cfg.risk, cfg.strategy)
CASES = [
    ("지금 설정 (수수료 0.015%×2, 거래세 0.20%, 한 칸 불리)", {}),
    ("한 칸 불리함 없음 (수수료·세금만)", {"slippage_ticks": 0}),
    ("수수료·세금 없음 (한 칸 불리함만)", {"commission_rate": 0.0, "sell_tax_rate_stock": 0.0}),
    ("비용 전부 0 (가격만)", {"commission_rate": 0.0, "sell_tax_rate_stock": 0.0,
                          "slippage_ticks": 0}),
]
for label, patch in CASES:
    costs_cfg = dict(cfg.strategy.get("costs") or {}, **patch)
    data, costs, groups = runner.load_data(conn, costs_cfg)
    mf = runner.guard_filter(data, cfg.strategy)
    res = runner.run_single(data, costs, groups, det, ex, ses, lim, mf)
    print(label)
    for group, g in res["groups"].items():
        m = g["metrics"]
        print(f"   {group:5s} 거래 {m['n']:3d}번 · 한 번 평균 {m['expectancy']*100:+.3f}% "
              f"({m['expectancy']*300000:+,.0f}원) · 이익으로 끝난 비율 {m['positive_rate']:.0%} · "
              f"90% 구간 {m['ci_low']*100:+.3f}% ~ {m['ci_high']*100:+.3f}%")
data, _, groups = runner.load_data(conn, None)
for sid in ("KR:069500", "KR:005930"):
    days = sorted(data[sid])
    first, last = data[sid][days[0]][0].open, data[sid][days[-1]][-1].close
    print(sid, days[0], "→", days[-1], f"{first:,.0f} → {last:,.0f} ({last/first-1:+.1%})")
