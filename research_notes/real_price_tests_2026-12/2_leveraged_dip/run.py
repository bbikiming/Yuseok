"""배수 ETF 가설 시험. 저장소의 과거 시험 엔진을 그대로 쓰고, 미국 종목은 호가 한 칸만 0.01달러로 바꾼다."""
import json, math, sys
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
sys.path.insert(0, str(Path(__file__).parent))
import plan
from puddle_trader.backtest import engine, runner
from puddle_trader.bars import Bar, group_by_day
from puddle_trader.config import AppConfig
from puddle_trader.costs import CostModel
from puddle_trader.strategy.detector import DetectorParams

RAW = Path(sys.argv[1])
cfg = AppConfig.load(local=False)
KST, NY = timezone(timedelta(hours=9)), ZoneInfo("America/New_York")


@dataclass(frozen=True)
class USCost(CostModel):
    def tick(self, price: float) -> float:
        return 0.01


def us_ticks(on: bool):
    """엔진이 목표가·손절가를 맞추는 한 칸의 크기."""
    if on:
        engine.ceil_to_tick = lambda p, _t=None: math.ceil(p * 100 - 1e-9) / 100
        engine.floor_to_tick = lambda p, _t=None: math.floor(p * 100 + 1e-9) / 100
    else:
        from puddle_trader import costs
        engine.ceil_to_tick, engine.floor_to_tick = costs.ceil_to_tick, costs.floor_to_tick


def load(ticker: str, tz, open_, close_) -> dict:
    raw = json.loads((RAW / f"{ticker}.json").read_text())["bars"]
    bars = []
    for ts, (o, h, l, c, v) in sorted((int(k), v) for k, v in raw.items()):
        t = datetime.fromtimestamp(ts, tz)
        if open_ <= t.time() < close_ and t.second == 0:
            bars.append(Bar(t, o, h, l, c, v))
    return group_by_day(bars)


def universe(names: dict, market: str):
    data, costs, groups = {}, {}, {}
    for code in names:
        if market == "US":
            sid, by_day = f"US:{code}", load(code, NY, dtime(9, 30), dtime(16, 0))
            costs[sid] = USCost("ETF", plan.US_COSTS["commission_rate"],
                                plan.US_COSTS["sell_tax_rate_etf"], plan.US_COSTS["slippage_ticks"])
        else:
            sid, by_day = f"KR:{code}", load(code + ".KS", KST, dtime(9, 0), dtime(15, 0))
            costs[sid] = CostModel.from_config(cfg.strategy.get("costs"), "ETF")
        data[sid], groups[sid] = by_day, "ETF"
    return data, costs, groups


def params(market: str, costs_cfg):
    strat = dict(cfg.strategy)
    strat["exit"] = dict(strat.get("exit") or {}, max_hold_minutes=plan.MAX_HOLD_MINUTES)
    strat["costs"] = dict(strat.get("costs") or {}, **(costs_cfg or {}))
    strat["session"] = ({"open": "09:30", "close": "16:00", "skip_open_minutes": 10,
                         "skip_close_minutes": 35} if market == "US" else
                        {"open": "09:00", "close": "15:00", "skip_open_minutes": 10,
                         "skip_close_minutes": 35})       # 야후의 국내 자료는 14:59 까지
    return (DetectorParams.from_config(strat), engine.ExitParams.from_config(strat),
            engine.SessionParams.from_config(strat), engine.LimitParams.from_config(cfg.risk, strat))


def fmt(m, unit):
    if not m["n"]:
        return "거래 없음"
    return (f"거래 {m['n']:3d}번 · 한 번 평균 {m['expectancy']*100:+.3f}% ({m['expectancy']*unit:+,.0f}원) · "
            f"이익 {m['positive_rate']:.0%} · 90% 구간 {m['ci_low']*100:+.2f}%~{m['ci_high']*100:+.2f}% · "
            f"거래한 날 {m['days']}일 · 가장 나빴던 하루 {m['worst_day']*100:+.2f}%")


def combo_name(c):
    return (f"목표 {c['take_profit_rate']*100:.1f}%/손절 {abs(c['stop_loss_rate'])*100:.1f}% · "
            f"{abs(c['min_drop_rate'])*100:.1f}~{abs(c['max_drop_rate'])*100:.0f}% 급락 · 시작 {c['skip_open_minutes']}분 뒤")


def study(title, names, market, costs_cfg):
    us_ticks(market == "US")
    data, costs, groups = universe(names, market)
    det, ex, ses, lim = params(market, costs_cfg)
    days = runner.all_days(data)
    print(f"\n{'=' * 78}\n{title}: 종목 {len(data)}개, {len(days)}거래일 ({days[0]} ~ {days[-1]})")
    for sid, by in data.items():
        d0, d1 = min(by), max(by)
        px0, px1 = by[d0][0].open, by[d1][-1].close
        rng = sorted((max(b.high for b in bars) / min(b.low for b in bars) - 1) for bars in by.values())
        tick = costs[sid].tick(px1) / px1
        print(f"   {sid:10s} {names[sid.split(':')[1]]:28s} {px0:>10,.2f} → {px1:>10,.2f} ({px1/px0-1:+.1%}) · "
              f"하루 고저 폭 중앙값 {rng[len(rng)//2]:.1%} · 한 칸 {tick*100:.3f}%")
    unit = 300_000
    bt = {"grid": plan.GRID, "train_ratio": 0.7}
    combos = runner.grid_combos(plan.GRID, has_proxy=False)
    cache = engine.SignalCache()
    print("\n [전체 기간, 설정별] (가장 좋은 줄만 골라 읽으면 우연을 고르게 됩니다)")
    rows = []
    for c in combos:
        tr = runner._run_combo(data, costs, c, det, ex, ses, lim, None, None, cache)
        m = runner._summ(tr)
        rows.append((c, m, tr))
        print(f"   {combo_name(c):52s} {fmt(m, unit)}")
    pos = sum(1 for _, m, _ in rows if m["n"] and m["expectancy"] > 0)
    print(f"   → 12가지 중 평균이 0보다 큰 설정 {pos}가지, 그중 90% 구간 하한까지 0보다 큰 설정 "
          f"{sum(1 for _, m, _ in rows if m['n'] and m['ci_low'] > 0)}가지")
    res = runner.run_grid(data, costs, groups, det, ex, ses, lim, bt)["ETF"] if False else \
        runner.run_grid(data, costs, groups, det, ex, ses, lim, bt)["groups"]["ETF"]
    print(f"\n [공식 절차] 앞 {res['train_days']}일로 고르고 뒤 {res['test_days']}일로 확인")
    if res["best"]:
        b = res["best"]
        print(f"   고른 설정: {combo_name(b['combo'])}")
        print(f"   고른 구간: {fmt(b['in_sample'], unit)}")
        print(f"   확인 구간: {fmt(b['out_of_sample'], unit)}")
    print(f"   판정: {'통과' if res['passed'] else '통과 못 함'} — {'; '.join(res['reasons'])}")
    # 신호 자체의 힘: 신호 다음 봉 시가 → N분 뒤 종가 (비용·목표·손절 없이)
    print("\n [신호 뒤 가격] 비용·목표·손절 없이, 신호 다음 봉 시가에서 N분 뒤")
    for lo, hi in plan.GRID["drop_ranges"]:
        d2 = replace(det, min_drop_rate=lo, max_drop_rate=hi)
        fw = defaultdict(list)
        for sid, by in data.items():
            for day, bars in by.items():
                for i, _s in engine.day_signals(bars, d2):
                    if i + 1 >= len(bars):
                        continue
                    e = bars[i + 1].open
                    for n in (5, 15, 30, 60):
                        if i + 1 + n < len(bars):
                            fw[n].append((bars[i + 1 + n].close / e - 1, day))
        line = " · ".join(f"{n}분 {sum(x for x, _ in v)/len(v)*100:+.2f}% (오른 비율 {sum(1 for x, _ in v if x > 0)/len(v):.0%})"
                          for n, v in sorted(fw.items()))
        nsig = len(fw.get(5, []))
        ndays = len({d for _, d in fw.get(5, [])})
        print(f"   {abs(lo)*100:.1f}~{abs(hi)*100:.0f}% 급락 뒤 (신호 {nsig}번, {ndays}일): {line or '신호 없음'}")
    return rows, (data, costs, groups, det, ex, ses, lim)


out = {}
out["US"] = study("미국 지수 2배·3배 ETF", plan.US, "US", plan.US_COSTS)
out["CRYPTO"] = study("미국 상장 코인 2배 ETF", plan.CRYPTO, "US", plan.US_COSTS)
out["KR"] = study("국내 상장 2배 ETF (비교용)", plan.KR, "KR", plan.KR_COSTS)

# 미국 수수료 가정을 바꾸면
print(f"\n{'=' * 78}\n[미국 수수료 가정을 바꾸면] 12가지 설정의 평균(거래 수로 가중)과, 평균이 0보다 큰 설정 수")
for label, comm in (("편도 0% (수수료 없는 이벤트)", 0.0), ("편도 0.1% (가정)", 0.001), ("편도 0.25%", 0.0025)):
    for key, names in (("US", plan.US), ("CRYPTO", plan.CRYPTO)):
        us_ticks(True)
        data, costs, groups = universe(names, "US")
        costs = {k: replace(v, commission_rate=comm) for k, v in costs.items()}
        det, ex, ses, lim = params("US", dict(plan.US_COSTS, commission_rate=comm))
        cache = engine.SignalCache()
        tot_n = tot = pos = 0
        for c in runner.grid_combos(plan.GRID, has_proxy=False):
            m = runner._summ(runner._run_combo(data, costs, c, det, ex, ses, lim, None, None, cache))
            tot_n += m["n"]; tot += m["expectancy"] * m["n"]; pos += bool(m["n"] and m["expectancy"] > 0)
        print(f"   {label:28s} {key:6s} 평균 {tot/tot_n*100:+.3f}% · 0보다 큰 설정 {pos}/12")
