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
    assert found[0][0] == 35 and all(i >= 35 for i, _sig in found)
    assert len(engine.simulate_day("KR:T", bars, DET, EX, SES, COST)) == 1
    assert engine.day_signals(bars[:1], DET) == []


# ---- 판정 강화 -----------------------------------------------------------------
def test_confidence_interval_resamples_whole_days_when_days_are_known():
    # 하루에 10건씩 같은 방향으로 몰린 거래: 건별로 보면 확실해 보이지만, 날짜로는 3일뿐이다
    nets = [0.004] * 20 + [-0.003] * 10
    days = ["d1"] * 10 + ["d2"] * 10 + ["d3"] * 10
    naive = metrics.summarize(nets)
    by_day = metrics.summarize(nets, days=days)
    assert naive["expectancy"] == pytest.approx(by_day["expectancy"])
    assert naive["ci_low"] > 0 and by_day["ci_low"] < 0          # 날짜 단위로는 통과하지 못한다
    assert by_day["days"] == 3 and by_day["worst_day"] == pytest.approx(-0.03)
    assert metrics.passes(by_day, 20)[0] is False
    assert metrics.passes(naive, 20, min_days=5)[1] == ["거래일 수 부족(0<5)"]
    # 거래일이 하나뿐이면 흔들림을 잴 수 없다: 통과시키지 않는다
    one = metrics.summarize([0.004] * 60, days=["d1"] * 60)
    assert one["ci_low"] == float("-inf") and metrics.passes(one, 20)[0] is False
    # 유의수준을 낮추면(여러 번 본 경우) 하한이 더 내려간다
    spread = [0.004, -0.002, 0.003, 0.001, -0.001, 0.005] * 10
    dd = [f"d{k % 12}" for k in range(60)]
    wide = metrics.summarize(spread, days=dd, alpha=0.02)["ci_low"]
    assert wide < metrics.summarize(spread, days=dd, alpha=0.10)["ci_low"]


def test_verdict_rule_rarely_passes_a_strategy_with_no_edge():
    """평균이 0인 거래를 넣으면 통과하는 비율이 5% 안팎이어야 한다 (잘못 통과시키지 않는다)."""
    import random

    rng = random.Random(3)
    passed = 0
    for seed in range(300):
        nets = [rng.gauss(0.0, 0.006) for _ in range(60)]
        days = [f"d{k // 3}" for k in range(60)]                  # 20일, 하루 3건
        lo, _hi = metrics.bootstrap_mean_ci(nets, n_boot=400, groups=days, seed=seed)
        mean = sum(nets) / len(nets)
        passed += mean > 0 and lo > 0
    assert passed / 300 <= 0.09


def test_strict_fill_requires_price_to_trade_through_the_target():
    bars = day_with_outcome(DAY, "win")                           # 고가 100,400 / 목표가 100,300
    assert _one("win").result == "WIN"
    strict = engine.ExitParams(tp_through_ticks=1)                # 100,400 이상이어야 체결
    assert engine.simulate_day("KR:T", bars, DET, strict, SES, COST)[0].result == "WIN"
    stricter = engine.ExitParams(tp_through_ticks=2)              # 100,500: 닿지 못했다
    assert engine.simulate_day("KR:T", bars, DET, stricter, SES, COST)[0].result != "WIN"


# ---- 체결 규칙 불변식 ------------------------------------------------------------
def test_signals_never_use_bars_from_the_future():
    """어느 시점의 신호든, 그 시점까지의 봉만 가지고 다시 계산해도 같아야 한다."""
    from puddle_trader.strategy.detector import evaluate

    for outcome in ("win", "loss", "both", "timeout"):
        bars = day_with_outcome(DAY, outcome)
        for i in range(len(bars)):
            full, cut = evaluate(bars, i, DET), evaluate(bars[: i + 1], i, DET)
            assert (full is None) == (cut is None)
            if full is not None:
                assert (full.score, full.features) == (cut.score, cut.features)


def test_fills_happen_after_the_signal_and_inside_the_bar():
    """진입은 신호 봉이 끝난 뒤, 체결가는 그 봉이 실제로 거래된 범위(±한 칸) 안이어야 한다."""
    tick = 100
    for outcome in ("win", "loss", "both", "timeout"):
        bars = {b.ts.isoformat(): b for b in day_with_outcome(DAY, outcome)}
        for t in engine.simulate_day("KR:T", list(bars.values()), DET, EX, SES, COST):
            assert t.entry_time > t.signal_time and t.exit_time >= t.entry_time
            entry_bar, exit_bar = bars[t.entry_time], bars[t.exit_time]
            assert entry_bar.low <= t.entry_price <= entry_bar.high + tick
            assert exit_bar.low - tick <= t.exit_price <= exit_bar.high
            assert t.entry_price == entry_bar.open + tick          # 다음 봉 시가에서 한 칸 불리하게


def test_no_entry_when_the_next_bar_is_far_away():
    """신호 뒤 거래가 끊겨 다음 봉이 한참 뒤에 오면, 그 가격에 샀다고 보지 않는다."""
    bars = [b for b in day_with_outcome(DAY, "win")
            if not (36 <= (b.ts.hour - 9) * 60 + b.ts.minute <= 45)]     # 09:36~09:45 봉 없음
    assert engine.simulate_day("KR:T", bars, DET, EX, SES, COST) == []
