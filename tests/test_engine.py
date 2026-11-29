from datetime import date

import pytest
from helpers import day_with_outcome

from puddle_trader.backtest import engine, metrics
from puddle_trader.costs import CostModel
from puddle_trader.strategy.detector import DetectorParams

DAY = date(2026, 3, 25)
DET, EX, SES = DetectorParams(), engine.ExitParams(), engine.SessionParams()
COST = CostModel.from_config(None, "STOCK")


def _one(outcome):
    trades = engine.simulate_day("KR:TEST", day_with_outcome(DAY, outcome), DET, EX, SES, COST)
    assert len(trades) == 1
    return trades[0]


def test_entry_is_next_bar_open_plus_one_tick():
    t = _one("win")
    assert t.signal_time.endswith("09:35:00+09:00")
    assert t.entry_time.endswith("09:36:00+09:00")
    assert t.entry_price == 99400          # 시가 99,300 + 1틱(100원)


def test_take_profit_fills_at_target():
    t = _one("win")
    assert t.result == "WIN"
    assert t.exit_price == 100300          # ceil(99,400 × 1.009) → 100,300
    assert t.net_rate == pytest.approx(100300 * (1 - 0.00215) / (99400 * 1.00015) - 1)
    assert t.net_rate < t.gross_rate


def test_stop_loss_fills_one_tick_below_stop():
    t = _one("loss")
    assert t.result == "LOSS"
    assert t.exit_price == 98800           # 손절가 98,900 - 1틱


def test_stop_wins_when_both_touched_in_same_bar():
    assert _one("both").result == "LOSS"


def test_timeout_exits_at_close_after_max_hold():
    t = _one("timeout")
    assert t.result == "TIMEOUT"
    assert t.exit_time.endswith("09:50:00+09:00")   # 09:36 진입 + 15분 → 09:50 봉 종가
    assert t.exit_price == 99400
    assert t.net_rate < 0                  # 제자리여도 비용만큼 손실


def test_skip_open_window_blocks_early_signal():
    late = engine.SessionParams(skip_open_minutes=45)
    assert engine.simulate_day("KR:T", day_with_outcome(DAY, "win"), DET, EX, late, COST) == []


def test_daily_cap_keeps_earliest_entries():
    data = {f"KR:{k}": {DAY: day_with_outcome(DAY, "win")} for k in "ABC"}
    costs = dict.fromkeys(data, COST)
    limits = engine.LimitParams(max_daily_entries=2)
    assert len(engine.run(data, costs, DET, EX, SES, limits)) == 2


def test_market_filter_blocks_when_proxy_is_falling():
    bars = day_with_outcome(DAY, "win")
    # 지수 대용 종목이 계속 하락 중 (5분 수익률 약 -1%)
    closes = {b.ts: 100.0 * 0.998 ** k for k, b in enumerate(bars)}
    mf = engine.MarketFilter(closes=closes)
    assert engine.simulate_day("KR:T", bars, DET, EX, SES, COST, market_filter=mf) == []


def test_metrics_and_pass_criteria():
    good = [0.004] * 40 + [-0.003] * 20
    m = metrics.summarize(good)
    assert m["n"] == 60 and m["expectancy"] == pytest.approx(0.0016667, rel=1e-3)
    assert m["ci_low"] > 0 and m["max_consec_loss"] == 20
    assert metrics.passes(m, 50)[0]

    assert not metrics.passes(metrics.summarize(good[:20]), 50)[0]           # 표본 부족
    bad = metrics.summarize([0.005] * 30 + [-0.009] * 30)
    ok, reasons = metrics.passes(bad, 50)
    assert not ok and "기대값" in reasons[0]
    noisy = metrics.summarize([0.02, -0.019] * 30)       # 평균은 양수지만 구간이 0 을 포함
    assert noisy["expectancy"] > 0 and not metrics.passes(noisy, 50)[0]
    assert metrics.bootstrap_mean_ci(good) == metrics.bootstrap_mean_ci(good)  # 재현성


def test_entry_model_changes_fill_price():
    from dataclasses import replace

    bars = day_with_outcome(DAY, "win")
    fills = {
        m: engine.simulate_day("KR:T", bars, DET, replace(EX, entry_model=m), SES, COST)[0]
        .entry_price
        for m in ("open", "mid", "worst")
    }
    # 다음 봉: 시가 99,300 / 고가 99,600 / 종가 99,500. 각각 +1틱
    assert fills == {"open": 99400, "mid": 99500, "worst": 99700}


def test_signal_cache_gives_the_same_trades_as_computing_every_time():
    """그리드는 조합만 바꿔 같은 봉을 여러 번 돈다. 신호 판단을 나눠 써도 결과가 같아야 한다."""
    data = {f"KR:{k}": {DAY: day_with_outcome(DAY, kind),
                        date(2026, 3, 26): day_with_outcome(date(2026, 3, 26), "loss")}
            for k, kind in enumerate(("win", "loss", "timeout", "both"))}
    costs = dict.fromkeys(data, COST)
    cache = engine.SignalCache()
    for ex in (EX, engine.ExitParams(take_profit_rate=0.012, stop_loss_rate=-0.006)):
        for ses in (SES, engine.SessionParams(skip_open_minutes=30)):
            plain = engine.run(data, costs, DET, ex, ses)
            cached = engine.run(data, costs, DET, ex, ses, cache=cache)
            assert [t.to_dict() for t in cached] == [t.to_dict() for t in plain]
            assert plain or ses.skip_open_minutes == 30
    # 탐지 조건이 다르면 따로 계산한다 (앞의 결과를 잘못 재사용하지 않는다)
    strict = DetectorParams(min_drop_rate=-0.03)
    assert engine.run(data, costs, strict, EX, SES, cache=cache) == []
    assert engine.run(data, costs, DET, EX, SES, cache=cache)


def test_day_signals_lists_only_bars_where_the_rule_fires():
    bars = day_with_outcome(DAY, "win")
    found = engine.day_signals(bars, DET)
    # 09:35 봉에서 신호가 난다. 그다음 봉도 조건에 맞지만, 보유 중이라 실제로는 건너뛴다.
    assert [i for i, _sig in found][0] == 35 and all(i >= 35 for i, _sig in found)
    assert len(engine.simulate_day("KR:T", bars, DET, EX, SES, COST)) == 1
    assert engine.day_signals(bars[:1], DET) == []
