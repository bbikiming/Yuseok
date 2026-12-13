"""하루 한 번 점검하는 방식 ("천천히"): 규칙, 가격, 지난 기록, 점검."""
from __future__ import annotations

import math
import random
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from puddle_trader import config as config_mod
from puddle_trader.db import init_db
from puddle_trader.db.database import connect
from puddle_trader.slow import (
    audit,
    daily,
    history,
    ledger,
    prices,
    rules,
    runner,
    sizing,
    track,
)
from puddle_trader.slow.settings import Pair, SlowConfig

REPO = Path(__file__).resolve().parents[1]
PAIR = Pair("나스닥100", "QQQ", "QLD", 2, "QQQ")
# 시험용 시장은 평일마다 열린다 (미국 휴장일 달력은 따로 시험한다)
CFG = SlowConfig(pairs=(PAIR,), trend_published=date(2016, 3, 3), calendar="weekdays")
NY = "America/New_York"


def weekdays(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def walk(n: int, seed: int = 1, drift: float = 0.0004, vol: float = 0.012) -> list[float]:
    rng, px, out = random.Random(seed), 100.0, []
    for _ in range(n):
        px *= 1 + rng.gauss(drift, vol)
        out.append(px)
    return out


def series(symbol: str, closes: list[float], start: date = date(2012, 1, 2)) -> prices.Series:
    return prices.Series(symbol, tuple(weekdays(start, len(closes))), tuple(closes))


def calm(n: int) -> list[float]:
    """조금씩 오르며 잔잔하게 출렁이는 가격 (드물게 나쁜 주가 저절로 생기지 않는다)."""
    return [100.0 * 1.0008 ** i * (1 + 0.004 * math.sin(i * 0.9)) for i in range(n)]


# ---- 규칙 ---------------------------------------------------------------------
def test_trend_compares_the_close_with_the_200_day_average():
    flat = [100.0] * 199
    assert rules.trend(flat) is None                                  # 199일로는 판단하지 않는다
    up = rules.trend([*flat, 101.0])
    assert up.state == rules.HOLD and up.average == pytest.approx(100.005)
    assert up.gap == pytest.approx(101 / 100.005 - 1)
    assert rules.trend([*flat, 99.0]).state == rules.CASH
    assert rules.trend([100.0] * 200).state == rules.CASH        # 딱 평균이면 현금 (위여야 든다)
    # 평균은 마지막 200일만 본다
    assert rules.trend([1.0] * 500 + [100.0] * 199 + [101.0]).average == pytest.approx(100.005)


def test_panic_week_needs_a_rare_bad_week_and_a_high_fear_index():
    p = rules.PanicParams()
    quiet = calm(258)
    quiet[-1] = quiet[-6] * 1.03                                      # 마지막 한 주는 좋았다
    assert rules.panic_week(quiet[:-1], 40.0) is None                 # 257일로는 판단하지 않는다
    assert rules.panic_week(quiet, 40.0).signal is False              # 나쁜 한 주가 아니다
    crash = [*quiet[:-1], quiet[-6] * 0.90]                           # 마지막 한 주에 −10%
    reading = rules.panic_week(crash, 35.0)
    assert reading.week_return == pytest.approx(-0.10) and reading.weak_week and reading.signal
    assert rules.panic_week(crash, 29.9).signal is False              # 공포 지수가 30 미만
    assert rules.panic_week(crash, 30.0).signal is True
    none = rules.panic_week(crash, None)                         # 공포 지수를 모르면 내지 않는다
    assert none.weak_week and none.signal is False and none.state == rules.NONE
    # 비교 대상에 오늘은 넣지 않는다: 지난 252일의 한 주 수익률 중 6번째로 낮은 값이 경계
    n = len(crash)
    past = sorted(crash[i] / crash[i - 5] - 1 for i in range(n - 1 - 252, n - 1))
    assert reading.cutoff == pytest.approx(past[int(252 * p.percentile)])


def test_rules_never_look_past_the_day_being_judged():
    closes = walk(700, seed=7, vol=0.02)
    s = series("QQQ", closes)
    states = history.trend_states(s, CFG.trend)
    for i in (199, 250, 431, 699):
        assert states[i] == rules.trend(closes[: i + 1]).state        # 그날까지만으로 다시 계산
        cut = [*closes[: i + 1], 1e9, 1e-9]                           # 뒤에 무엇이 오든 같다
        assert rules.trend(cut[: i + 1]).state == states[i]
    assert states[198] is None


# ---- 지난 기록 ------------------------------------------------------------------
def reference_trend(signal: list[float], hold: list[float], cost: float) -> tuple[float, int]:
    """시험 스크립트(research_notes/.../4_trend_200d/run.py)와 같은 순서로 따로 계산한 값."""
    n = len(signal)
    above = [None] * n
    for i in range(199, n):
        above[i] = signal[i] > sum(signal[i - 199: i + 1]) / 200
    equity, switches, prev = 1.0, 0, False
    for i in range(201, n):
        held = bool(above[i - 2])
        r = hold[i] / hold[i - 1] - 1 if held else 0.0
        if held != prev and i > 201:
            switches += 1
        if held != (bool(above[i - 3]) if i > 201 else False):
            r -= cost
        equity *= 1 + r
        prev = held
    return equity, switches


def test_trend_history_matches_an_independent_calculation():
    sig = walk(1500, seed=3, vol=0.015)
    hold = [100.0]
    for i in range(1, len(sig)):
        hold.append(hold[-1] * (1 + 2 * (sig[i] / sig[i - 1] - 1)))   # 정확히 2배짜리 가상 종목
    out = history.trend_history(PAIR, series("QQQ", sig), series("QLD", hold), CFG)
    whole = out["periods"][0]
    equity, switches = reference_trend(sig, hold, CFG.switch_cost)
    assert whole["label"] == "전체" and whole["rule"].multiple == pytest.approx(equity)
    assert whole["switches"] == switches
    assert [p["label"] for p in out["periods"]] == ["전체", "규칙 공개 전", "규칙 공개 뒤"]
    assert 0 < whole["time_in_market"] < 1 and whole["rule"].max_drawdown < 0
    # 가장 깊은 하락은 계속 들고 있던 경우가 더 깊거나 같다 (현금으로 있던 날은 내리지 않는다)
    assert out["changes"] and out["changes"][-1][1] in (rules.HOLD, rules.CASH)


def test_history_before_the_leveraged_etf_existed_is_built_and_labelled():
    sig = walk(1200, seed=5)
    hold_all = [100.0]
    for i in range(1, len(sig)):
        hold_all.append(hold_all[-1] * (1 + 2 * (sig[i] / sig[i - 1] - 1)))
    s = series("QQQ", sig)
    late = prices.Series("QLD", s.days[600:], tuple(hold_all[600:]))   # 600일째에 상장
    rate = prices.Series("^IRX", s.days, tuple([0.0] * len(sig)))
    with_rate = history.trend_history(PAIR, s, late, SlowConfig(pairs=(PAIR,), expense=0.0), rate)
    assert with_rate["synthetic"] is True and with_rate["real_from"] == s.days[600]
    full = history.trend_history(PAIR, s, series("QLD", hold_all), SlowConfig(pairs=(PAIR,)))
    # 이자 0, 보수 0 이면 만든 값은 실제 2배 종목과 같다
    assert with_rate["periods"][0]["rule"].multiple == pytest.approx(
        full["periods"][0]["rule"].multiple)
    without = history.trend_history(PAIR, s, late, SlowConfig(pairs=(PAIR,)))
    assert without["periods"][0]["rule"].start >= s.days[600]         # 만들지 않으면 상장 뒤만


def test_panic_history_buys_the_day_after_and_skips_overlapping_signals():
    closes = calm(300)
    closes[280] = closes[275] * 0.90                                  # 한 주에 −10%
    closes[281] = closes[280] * 0.97                             # 다음 날도 나쁜 한 주로 보인다
    for i in range(282, 300):
        closes[i] = closes[281] * (1 + 0.01 * (i - 281))
    s = series("QQQ", closes)
    fear = prices.Series("^VIX", s.days, tuple(35.0 if i >= 280 else 15.0 for i in range(300)))
    out = history.panic_history(PAIR, s, s, fear, CFG)
    assert out["n"] == 1                                              # 들고 있는 동안의 신호는 무시
    e = out["events"][0]
    assert (e["signal_day"], e["buy_day"], e["sell_day"]) == (s.days[280], s.days[281],
                                                               s.days[286])
    c = CFG.switch_cost
    assert e["return"] == pytest.approx(closes[286] * (1 - c) / (closes[281] * (1 + c)) - 1)
    assert out["worst"] == e["return"] and out["win_rate"] == 1.0
    low = prices.Series("^VIX", s.days, tuple([15.0] * 300))
    assert history.panic_history(PAIR, s, s, low, CFG)["n"] == 0      # 공포 지수가 낮으면 없음


# ---- 가격 ---------------------------------------------------------------------
def yahoo_body(days: list[date], closes: list[float], tz: str = NY, hour: int = 14) -> dict:
    ts = [int(datetime(d.year, d.month, d.day, hour, 30, tzinfo=timezone.utc).timestamp())
          for d in days]
    return {"chart": {"result": [{
        "meta": {"exchangeTimezoneName": tz}, "timestamp": ts,
        "indicators": {"quote": [{"close": closes}],
                       "adjclose": [{"adjclose": [c * 0.5 if c else None for c in closes]}]}}]}}


def test_yahoo_prices_are_parsed_and_only_the_symbol_is_sent():
    seen = []
    days = weekdays(date(2026, 12, 7), 3)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "BAD" in request.url.path:
            return httpx.Response(404, json={"chart": {"result": None}})
        if "TXT" in request.url.path:
            return httpx.Response(200, text="<html>")
        return httpx.Response(200, json=yahoo_body(days, [100.0, None, 102.0]))

    src = prices.YahooDaily(httpx.Client(transport=httpx.MockTransport(handler)))
    rows, tz = src.daily("^VIX")
    assert tz == NY and [r.day for r in rows] == [days[0], days[2]]   # 값이 빈 날은 뺀다
    assert rows[0] == prices.DayPrice(days[0], 100.0, 50.0)           # 판단용은 수정 종가
    req = seen[0]
    assert req.url.path == "/v8/finance/chart/%5EVIX" or "^VIX" in req.url.path
    assert set(req.url.params) == {"interval", "period1", "period2"}
    assert "authorization" not in req.headers and "cookie" not in req.headers
    for bad in ("BAD", "TXT"):
        with pytest.raises(prices.PriceError):
            src.daily(bad)
    # 한국 종목은 한국 날짜로 읽는다 (00:00 UTC = 09:00 KST)
    kr = prices.YahooDaily(httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=yahoo_body(days, [1.0, 2.0, 3.0], "Asia/Seoul", 0)))))
    assert [r.day for r in kr.daily("069500.KS")[0]] == days


def test_a_bar_that_is_still_trading_is_not_used():
    days = weekdays(date(2026, 12, 9), 3)                              # 수, 목, 금
    rows = [prices.DayPrice(d, 100.0, 100.0) for d in days]
    during = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)        # 금요일 10:00 뉴욕
    assert [r.day for r in prices.finished(rows, NY, during)] == days[:2]
    just_closed = datetime(2026, 12, 11, 21, 10, tzinfo=timezone.utc)  # 16:10, 아직 여유 시간 안
    assert len(prices.finished(rows, NY, just_closed)) == 2
    after = datetime(2026, 12, 11, 21, 30, tzinfo=timezone.utc)        # 16:30
    assert len(prices.finished(rows, NY, after)) == 3
    weekend = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)
    assert len(prices.finished(rows, NY, weekend)) == 3


# ---- 하루 한 번의 점검 ------------------------------------------------------------
class FakeSource:
    name = "fake"

    def __init__(self, data: dict[str, tuple[list[date], list[float]]]):
        self.data, self.fail, self.calls = data, set(), []

    def daily(self, symbol):
        self.calls.append(symbol)
        if symbol in self.fail or symbol not in self.data:
            raise prices.PriceError(f"{symbol}: 응답 500")
        days, closes = self.data[symbol]
        return [prices.DayPrice(d, c, c) for d, c in zip(days, closes, strict=True)], NY


@pytest.fixture
def conn(tmp_path):
    init_db(tmp_path / "t.sqlite")
    c = connect(tmp_path / "t.sqlite")
    yield c
    c.close()


def market(n: int = 320, start: date = date(2025, 6, 2)) -> tuple[list[date], list[float]]:
    """오르다가(들고 있기) 마지막 8일에 크게 빠져(현금) 공포 주간까지 나는 가격."""
    days = weekdays(start, n)
    closes = calm(n - 8)
    top = closes[-1]
    closes += [top * 1.001, top * 1.002, top * 1.001, top * 0.99, top * 0.96, top * 0.90,
               top * 0.84, top * 0.80]
    return days, closes


def source_upto(k: int) -> FakeSource:
    """처음 k 거래일만 아는 출처. 공포 지수는 마지막 3일(317일째부터)만 높다."""
    days, closes = market()
    d, c = days[:k], closes[:k]
    fear = [35.0 if i >= 317 else 15.0 for i in range(k)]
    return FakeSource({"QQQ": (d, c), "QLD": (d, c), "^VIX": (d, fear), "^IRX": (d, [4.0] * k)})


def after_close(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 22, 0, tzinfo=timezone.utc)


def test_first_check_records_the_state_without_calling_it_a_change(conn):
    days, _ = market()
    res = daily.check(conn, CFG, source_upto(312), after_close(days[311]))
    assert res.ok and res.failed == {}
    r = res.pairs[0]
    assert r.first_run and r.day == days[311] and r.trend.state == rules.HOLD
    assert r.trend_changed == [] and r.panic_days == []
    text = "\n".join(daily.sentences(res, CFG))
    assert "지금은 '들고 있기'예요" in text and "처음 점검" in text and "신호 없음" in text
    assert "주문은 직접" in text
    rows = conn.execute("SELECT day, rule, state FROM slow_signals ORDER BY rule").fetchall()
    assert [tuple(r) for r in rows] == [(days[311].isoformat(), "panic_week", "none"),
                                        (days[311].isoformat(), "trend", "hold")]
    # 같은 날 다시 돌려도 줄이 늘지 않는다
    daily.check(conn, CFG, source_upto(312), after_close(days[311]))
    assert conn.execute("SELECT COUNT(*) FROM slow_signals").fetchone()[0] == 2


def test_a_change_is_reported_on_the_day_it_happened_even_after_days_off(conn):
    days, closes = market()
    daily.check(conn, CFG, source_upto(312), after_close(days[311]))
    # 며칠 꺼 두었다가 다시 켰다: 그 사이의 날들을 차례로 계산한다
    res = daily.check(conn, CFG, source_upto(320), after_close(days[319]))
    r = res.pairs[0]
    assert not r.first_run and r.trend.state == rules.CASH
    states = history.trend_states(prices.Series("QQQ", tuple(days), tuple(closes)), CFG.trend)
    flip = next(days[i] for i in range(312, 320) if states[i] == rules.CASH)
    assert r.trend_changed == [(flip, rules.CASH)]
    assert r.panic_days and all(d in days[317:] for d in r.panic_days)  # 공포 지수가 높던 날만
    stored = conn.execute("SELECT COUNT(*) FROM slow_signals WHERE rule = 'trend'").fetchone()[0]
    assert stored == 1 + 8                                               # 빠진 8일이 모두 기록됨
    text = "\n".join(daily.sentences(res, CFG))
    assert f"{flip} 에 '현금으로 있기'로 바뀌었어요" in text and "QLD 를 파는 것" in text
    assert "신호가 났어요" in text and "QQQ 를 사서 5거래일 뒤에 파는 것" in text
    # 다음 점검에서 같은 변화를 다시 알리지 않는다
    again = daily.check(conn, CFG, source_upto(320), after_close(days[319]))
    assert again.pairs[0].trend_changed == [] and again.pairs[0].panic_days == []
    assert "그대로예요" in "\n".join(daily.sentences(again, CFG))


def test_no_judgement_when_prices_cannot_be_fetched(conn):
    days, _ = market()
    src = source_upto(320)
    src.fail = {"QQQ"}
    res = daily.check(conn, CFG, src, after_close(days[319]))
    assert not res.ok and "QQQ" in res.failed and res.pairs == []
    assert conn.execute("SELECT COUNT(*) FROM slow_signals").fetchone()[0] == 0
    assert daily.sentences(res, CFG)[0].startswith("[확인 필요] 오늘은 가격을 받지 못해")
    # 금리는 판단에 쓰이지 않는다: 못 받아도 점검은 한다
    src.fail = {"^IRX"}
    res = daily.check(conn, CFG, src, after_close(days[319]))
    assert res.ok and "판단에는 쓰이지 않습니다" in "\n".join(daily.sentences(res, CFG))
    # 실패한 종목의 예전 값은 지우지 않는다
    src.fail = {"QLD"}
    daily.check(conn, CFG, src, after_close(days[319]))
    assert len(prices.load(conn, "QLD")) == 320


def test_missing_fear_index_for_the_day_gives_no_panic_signal_and_says_so(conn):
    days, _ = market()
    src = source_upto(320)
    src.data["^VIX"] = (days[:319], [35.0] * 319)                       # 마지막 날 값이 없다
    res = daily.check(conn, CFG, src, after_close(days[319]))
    r = res.pairs[0]
    assert r.panic.weak_week and r.panic.vix is None and not r.panic.signal
    assert "공포 지수가 아직 없어요" in "\n".join(daily.sentences(res, CFG))


def test_todays_unfinished_bar_does_not_change_the_state(conn):
    days, _ = market()
    d = days[316]
    midday = datetime(d.year, d.month, d.day, 17, 0, tzinfo=timezone.utc)
    res = daily.check(conn, CFG, source_upto(317), midday)              # 317번째 날의 장중
    assert res.pairs[0].day == days[315]                                # 어제 종가까지만 본다


# ---- 설정과 명령 ------------------------------------------------------------------
def test_shipped_config_uses_the_tested_numbers():
    cfg = SlowConfig.from_dict(__import__("yaml").safe_load(
        (REPO / "config" / "slow.yaml").read_text(encoding="utf-8")))
    assert cfg.trend == rules.TrendParams() and cfg.panic == rules.PanicParams()
    assert cfg.pairs[0].signal == "QQQ" and cfg.pairs[0].leverage == 2
    assert cfg.symbols() == ["QQQ", "QLD", "^VIX", "^IRX"]
    changed = SlowConfig.from_dict({"rules": {"trend": {"sma_days": 150}}})
    pair = cfg.pairs[0]
    assert changed.rules_hash(pair) != cfg.rules_hash(pair)        # 규칙을 바꾸면 지문이 바뀐다
    other = Pair(pair.name, "SPY", pair.hold, pair.leverage, pair.panic_hold)
    assert cfg.rules_hash(other) != cfg.rules_hash(pair)      # 판단용 종목을 바꿔도 바뀐다
    assert cfg.calendar == "us" and cfg.extra_pairs == ()


def test_commands_print_plain_sentences(tmp_path, monkeypatch):
    from puddle_trader import cli

    (tmp_path / "config").mkdir()
    for name in ("app.yaml", "slow.yaml"):
        (tmp_path / "config" / name).write_text((REPO / "config" / name).read_text("utf-8"),
                                                encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", Path("config"))
    days, closes = market(700, date(2022, 1, 3))            # 지난 날짜로만 (오늘과 무관하게)
    data = dict.fromkeys(("QQQ", "QLD"), (days, closes))
    data["^VIX"] = (days, [15.0] * 700)
    data["^IRX"] = (days, [4.0] * 700)
    monkeypatch.setattr(prices, "default_source", lambda name="yahoo": FakeSource(data))
    runner = CliRunner()
    out = runner.invoke(cli.app, ["slow", "check"])
    assert out.exit_code == 0 and "나스닥100" in out.output and "추세:" in out.output
    out = runner.invoke(cli.app, ["slow", "history"])
    assert out.exit_code == 0
    assert "가장 깊은 하락" in out.output and "앞으로의 결과를 약속하지 않습니다" in out.output
    # 가장 나빴던 것을 수익률보다 먼저 보여 준다
    assert out.output.index("가장 깊은 하락") < out.output.index("규칙대로: 연")
    monkeypatch.setattr(prices, "default_source", lambda name="yahoo": FakeSource({}))
    out = runner.invoke(cli.app, ["slow", "check"])
    assert out.exit_code == 1 and "점검하지 못했어요" in out.output


def test_this_package_never_touches_order_endpoints():
    """주문은 사람이 한다. 이 묶음의 코드는 주문 API 도, 토스 API 클라이언트도 쓰지 않는다."""
    for path in (REPO / "src" / "puddle_trader" / "slow").glob("*.py"):
        code = path.read_text(encoding="utf-8")
        code = re.sub(r'""".*?"""', "", code, flags=re.S)               # 설명 글은 빼고 본다
        assert not re.search(r"/orders|place_order|TossClient|api\.endpoints", code), path.name


# ---- 크기 정하기 ----------------------------------------------------------------
WORST = sizing.Worst(trend_drawdown=0.75, panic_trade=0.16, since=date(2000, 1, 3),
                     synthetic=True)
TODAY = date(2026, 12, 14)          # 월요일


def test_weight_is_worked_back_from_the_loss_one_can_bear():
    assert sizing.max_trend_weight(10_000_000, 2_000_000, 0.0, WORST) == 0.26   # 20% ÷ 75%, 내림
    assert sizing.max_trend_weight(10_000_000, 2_000_000, 0.10, WORST) == 0.24  # 공포 주간 몫을 뺌
    assert sizing.max_trend_weight(10_000_000, 9_000_000, 0.0, WORST) == 1.0    # 100%를 넘지 않는다
    assert sizing.worst_loss(10_000_000, 0.26, 0.10, WORST) == pytest.approx(2_110_000)


def test_commitment_rejects_sizes_beyond_the_bearable_loss(conn):
    c = sizing.commit(conn, WORST, TODAY, total=10_000_000, max_loss=2_000_000,
                      pledge="  200만원까지는 규칙대로 간다  ")
    assert (c.trend_weight, c.panic_weight, c.effective_from) == (0.26, 0.0, TODAY)
    assert c.trend_amount == 2_600_000 and c.pledge == "200만원까지는 규칙대로 간다"
    assert sizing.current(conn, TODAY) == c
    with pytest.raises(sizing.SizingError) as err:                    # 견딜 손실을 넘는 크기
        sizing.commit(conn, WORST, TODAY, total=10_000_000, max_loss=2_000_000,
                      trend_weight=0.5)
    assert "26%까지" in str(err.value)
    for bad in ({"total": 0, "max_loss": 1}, {"total": 100, "max_loss": 200},
                {"total": 100, "max_loss": 50, "trend_weight": 0.9, "panic_weight": 0.2}):
        with pytest.raises(sizing.SizingError):
            sizing.commit(conn, WORST, TODAY, **bad)
    assert sizing.current(conn, TODAY) == c                           # 거절된 것은 남지 않는다


def test_growing_the_size_waits_for_the_next_trading_day(conn):
    first = sizing.commit(conn, WORST, TODAY, total=10_000_000, max_loss=2_000_000,
                          trend_weight=0.20)
    grown = sizing.commit(conn, WORST, TODAY, total=10_000_000, max_loss=2_000_000,
                          trend_weight=0.26)
    assert grown.effective_from == date(2026, 12, 15)
    assert sizing.current(conn, TODAY) == first and sizing.waiting(conn, TODAY) == grown
    assert sizing.current(conn, date(2026, 12, 15)) == grown
    # 기다리는 변경보다는 작지만 지금보다는 큰 값도 기다린다 (지금 적용 중인 것과 비교한다)
    mid = sizing.commit(conn, WORST, TODAY, total=10_000_000, max_loss=2_000_000,
                        trend_weight=0.23)
    assert mid.effective_from == date(2026, 12, 15) and sizing.waiting(conn, TODAY) == mid
    # 줄이는 변경은 바로 적용되고, 기다리던 변경은 사라진다
    small = sizing.commit(conn, WORST, TODAY, total=10_000_000, max_loss=2_000_000,
                          trend_weight=0.10)
    assert small.effective_from == TODAY and sizing.waiting(conn, TODAY) is None
    assert sizing.current(conn, TODAY) == small
    # 금요일에 늘리면 월요일부터
    fri = sizing.commit(conn, WORST, date(2026, 12, 18), total=20_000_000, max_loss=2_000_000,
                        trend_weight=0.05)
    assert fri.effective_from == date(2026, 12, 21)


def test_worst_case_comes_from_the_longest_stored_history(conn):
    days, closes = market(700, date(2022, 1, 3))
    hold = [100.0]
    for i in range(1, 700):
        hold.append(hold[-1] * (1 + 2 * (closes[i] / closes[i - 1] - 1)))
    with pytest.raises(sizing.SizingError):
        sizing.worst_case(conn, CFG, PAIR)                             # 가격이 없으면 말해 준다
    for symbol, values in (("QQQ", closes), ("QLD", hold), ("^VIX", [15.0] * 700)):
        rows = [prices.DayPrice(d, v, v) for d, v in zip(days, values, strict=True)]
        prices.store(conn, symbol, rows, "fake")
    worst = sizing.worst_case(conn, CFG, PAIR)
    out = history.trend_history(PAIR, prices.load(conn, "QQQ"), prices.load(conn, "QLD"), CFG)
    assert worst.trend_drawdown == pytest.approx(-out["periods"][0]["rule"].max_drawdown)
    assert worst.trend_drawdown > 0 and worst.panic_trade == 0.0 and worst.synthetic is False


# ---- 할 일 ---------------------------------------------------------------------
def commitment(trend: float = 0.25, panic: float = 0.0) -> sizing.Commitment:
    return sizing.Commitment(1, TODAY, 10_000_000, 2_000_000, trend, panic, "")


def checked(conn, k: int) -> daily.PairResult:
    days, _ = market()
    return daily.check(conn, CFG, source_upto(k), after_close(days[k - 1])).pairs[0]


def test_no_tasks_until_a_size_is_set(conn):
    assert ledger.plan(conn, CFG, checked(conn, 312), None) == []
    assert ledger.tasks(conn) == []


def test_trend_tasks_follow_the_rule_state_and_what_was_done(conn):
    days, _ = market()
    c = commitment()
    first = ledger.plan(conn, CFG, checked(conn, 312), c)              # 처음: 규칙은 들고 있기
    assert len(first) == 1
    buy = first[0]
    assert (buy.sleeve, buy.action, buy.symbol, buy.amount) == ("trend", "buy", "QLD", 2_500_000)
    assert buy.due_day == config_mod.next_weekday(days[311]) and not buy.late
    assert "아직 사지 않았어요" in buy.reason
    title, body = ledger.notice(buy)
    assert title == "[할 일 있음] QLD 를 약 250만원어치 사세요"
    assert "직접 넣어 주세요" in body and "주문을 넣지 않습니다" in body
    # 아직 하지 않았다: 다음 점검에서 같은 일을 또 만들지 않는다
    assert ledger.plan(conn, CFG, checked(conn, 313), c) == []
    assert ledger.holding(conn, PAIR.name, "trend") is None
    done = ledger.mark(conn, buy.id, "done", days[312], price=101.5, qty=17)
    assert done.status == "done" and done.price == 101.5
    assert ledger.holding(conn, PAIR.name, "trend").id == buy.id
    assert ledger.plan(conn, CFG, checked(conn, 314), c) == []         # 들고 있고 규칙도 들고 있기
    # 규칙이 현금으로 바뀌면 파는 일이 생긴다
    sell = ledger.plan(conn, CFG, checked(conn, 320), c)
    assert [(t.action, t.symbol, t.amount) for t in sell] == [("sell", "QLD", None)]
    assert ledger.notice(sell[0])[0] == "[할 일 있음] QLD 를 모두 파세요"
    with pytest.raises(ValueError):
        ledger.mark(conn, buy.id, "done", days[319])                   # 끝난 일은 다시 못 적는다
    ledger.mark(conn, sell[0].id, "done", days[319])
    assert ledger.holding(conn, PAIR.name, "trend") is None


def test_a_task_not_done_is_withdrawn_when_the_rule_flips_back(conn):
    c = commitment()
    buy = ledger.plan(conn, CFG, checked(conn, 312), c)[0]             # 사라는 일이 대기 중
    assert ledger.plan(conn, CFG, checked(conn, 320), c) == []         # 사기 전에 규칙이 현금으로
    row = next(t for t in ledger.tasks(conn) if t.id == buy.id)
    assert row.status == "superseded" and "다시 바뀌었어요" in row.note
    assert ledger.tasks(conn, "pending") == []                    # 들고 있지 않으니 팔 일도 없다


def test_skipping_is_recorded_and_does_not_count_as_holding(conn):
    days, _ = market()
    c = commitment()
    buy = ledger.plan(conn, CFG, checked(conn, 312), c)[0]
    skipped = ledger.mark(conn, buy.id, "skipped", days[312])
    assert skipped.status == "skipped" and skipped.done_day is None
    assert ledger.holding(conn, PAIR.name, "trend") is None
    with pytest.raises(ValueError):
        ledger.mark(conn, 999, "done", days[312])
    with pytest.raises(ValueError):
        ledger.mark(conn, buy.id, "pending", days[312])


def test_panic_week_buys_once_and_asks_to_sell_after_five_trading_days(conn):
    days, _ = market()
    c = commitment(trend=0.0, panic=0.10)
    assert ledger.plan(conn, CFG, checked(conn, 317), c) == []         # 아직 신호 전
    new = ledger.plan(conn, CFG, checked(conn, 318), c)                # 318번째 날 종가에 신호
    assert len(new) == 1
    buy = new[0]
    assert (buy.sleeve, buy.action, buy.symbol, buy.amount) == ("panic", "buy", "QQQ", 1_000_000)
    assert buy.signal_day == days[317] and "5거래일 뒤에 팝니다" in buy.reason
    assert ledger.plan(conn, CFG, checked(conn, 319), c) == []    # 대기 중이면 또 만들지 않는다
    ledger.mark(conn, buy.id, "done", days[318])
    assert ledger.plan(conn, CFG, checked(conn, 320), c) == []         # 산 지 2거래일
    # 가격이 더 쌓여 산 날 뒤로 4거래일이 지나면, 다음 거래일에 팔라는 일이 생긴다
    more_days = weekdays(days[0], 324)
    _, closes = market()
    full = FakeSource({
        "QQQ": (more_days, closes + [closes[-1]] * 4), "QLD": (more_days, closes + [1.0] * 4),
        "^VIX": (more_days, [15.0] * 324), "^IRX": (more_days, [4.0] * 324)})
    r = daily.check(conn, CFG, full, after_close(more_days[321])).pairs[0]
    assert r.day == more_days[323]
    sell = ledger.plan(conn, CFG, r, c)
    assert [(t.action, t.symbol) for t in sell] == [("sell", "QQQ")] and sell[0].late


def test_a_panic_buy_left_too_long_is_dropped(conn):
    days, _ = market()
    c = commitment(trend=0.0, panic=0.10)
    buy = ledger.plan(conn, CFG, checked(conn, 318), c)[0]
    more_days = weekdays(days[0], 324)
    _, closes = market()
    full = FakeSource({
        "QQQ": (more_days, closes + [closes[-1]] * 4), "QLD": (more_days, closes + [1.0] * 4),
        "^VIX": (more_days, [15.0] * 324), "^IRX": (more_days, [4.0] * 324)})
    r = daily.check(conn, CFG, full, after_close(more_days[323])).pairs[0]
    assert ledger.plan(conn, CFG, r, c) == []
    assert next(t for t in ledger.tasks(conn) if t.id == buy.id).status == "expired"


def test_size_and_task_commands(tmp_path, monkeypatch):
    from puddle_trader import cli, notify

    (tmp_path / "config").mkdir()
    for name in ("app.yaml", "slow.yaml"):
        (tmp_path / "config" / name).write_text((REPO / "config" / name).read_text("utf-8"),
                                                encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", Path("config"))
    for key in ("TRADEBOT_NOTIFY", "TRADEBOT_NTFY_TOPIC"):
        monkeypatch.delenv(key, raising=False)
    days, closes = market(700, date(2022, 1, 3))
    closes = closes[:-8] + [closes[-9] * (1 + 0.001 * i) for i in range(8)]   # 끝까지 오르는 장
    data = dict.fromkeys(("QQQ", "QLD"), (days, closes))
    data["^VIX"] = (days, [15.0] * 700)
    data["^IRX"] = (days, [4.0] * 700)
    monkeypatch.setattr(prices, "default_source", lambda name="yahoo": FakeSource(data))
    sent = []
    monkeypatch.setattr(notify, "send", lambda cfg, title, body, link=None: sent.append(title))
    runner = CliRunner()
    assert runner.invoke(cli.app, ["slow", "size"]).exit_code == 1     # 가격이 없으면 먼저 점검
    out = runner.invoke(cli.app, ["slow", "check"])
    assert out.exit_code == 0 and "크기를 아직 정하지 않아서" in out.output
    out = runner.invoke(cli.app, ["slow", "size"])
    assert out.exit_code == 0 and "가장 깊은 하락" in out.output
    assert "아직 정하지 않았어요" in out.output
    out = runner.invoke(cli.app, ["slow", "size", "--total", "10000000", "--max-loss", "100",
                                  "--trend-weight", "0.9"])
    assert out.exit_code == 1 and "받지 않았어요" in out.output
    out = runner.invoke(cli.app, ["slow", "size", "--total", "10000000", "--max-loss", "500000",
                                  "--trend-weight", "0.05", "--pledge", "끝까지 간다"])
    assert out.exit_code == 0 and "오늘부터 적용돼요" in out.output and "끝까지 간다" in out.output
    out = runner.invoke(cli.app, ["slow", "check"])
    assert "[연습 · 할 일 있음] QLD 를 약 50만원어치 사세요" in out.output   # 기본은 연습
    assert sent == []                                                  # 알림은 꺼져 있다
    monkeypatch.setenv("TRADEBOT_NOTIFY", "ntfy")
    monkeypatch.setenv("TRADEBOT_NTFY_TOPIC", "puddle-test")
    out = runner.invoke(cli.app, ["slow", "check"])
    assert "밀린 할 일: 1번" in out.output and sent == []          # 같은 일을 다시 알리지 않는다
    out = runner.invoke(cli.app, ["slow", "tasks"])
    assert "1번 [대기]" in out.output
    out = runner.invoke(cli.app, ["slow", "done", "1", "--price", "101.2", "--qty", "3"])
    assert out.exit_code == 0 and "한 것으로 적었어요" in out.output
    assert runner.invoke(cli.app, ["slow", "done", "1"]).exit_code == 1
    assert "1번 [했음]" in runner.invoke(cli.app, ["slow", "tasks"]).output
    # 직접 하는 것으로 바꾸면 연습 때 '했어요'로 적은 것은 넘어오지 않는다: 사라는 일부터 다시
    out = runner.invoke(cli.app, ["slow", "mode", "--real"])
    assert "직접 주문하며 따라가는 중" in out.output and "섞지 않아요" in out.output
    out = runner.invoke(cli.app, ["slow", "check"])
    assert "[할 일 있음] QLD 를 약 50만원어치 사세요" in out.output  # 직접 하는 중에는 표시 없음
    assert sent == ["[할 일 있음] QLD 를 약 50만원어치 사세요"]        # 알림을 켜 두었으면 한 번
    assert runner.invoke(cli.app, ["slow", "done", "2"]).exit_code == 0
    data["QQQ"] = (days, [*closes[:-1], closes[-1] * 0.5])           # 크게 빠져 현금으로 바뀜
    out = runner.invoke(cli.app, ["slow", "check"])
    assert "[할 일 있음] QLD 를 모두 파세요" in out.output
    assert "[할 일 있음] QLD 를 모두 파세요" in sent
    # 연습으로 되돌리면 연습 때의 기록이 다시 쓰인다 (연습으로는 아직 들고 있다)
    assert "연습으로 따라가는 중" in runner.invoke(cli.app, ["slow", "mode", "--practice"]).output
    out = runner.invoke(cli.app, ["slow", "check"])
    assert "[연습 · 할 일 있음] QLD 를 모두 파세요" in out.output
    runner.invoke(cli.app, ["slow", "mode", "--real"])
    out = runner.invoke(cli.app, ["slow", "follow"])
    assert out.exit_code == 0 and "첫 거래일의 종가가 들어오면" in out.output   # 오늘 정한 크기
    # 위에서 이미 기록한 날의 가격을 바꿨으므로, 규칙 대조가 그 날을 찾아낸다
    out = runner.invoke(cli.app, ["slow", "audit"])
    assert out.exit_code == 1 and "[확인 필요]" in out.output
    assert any("다시 계산한 값과 달라요" in t for t in sent)


# ---- 화면("천천히")의 서버 주소 ----------------------------------------------------
@pytest.fixture
def served_slow(tmp_path, monkeypatch):
    """설정을 복사한 빈 폴더에서 화면 서버를 띄운다. 가격은 가짜 출처에서 받는다."""
    import threading

    from test_ui import Api

    from puddle_trader.ui.runtime import UiApp
    from puddle_trader.ui.server import make_server

    (tmp_path / "config").mkdir()
    for name in ("app.yaml", "strategy.yaml", "risk.yaml", "favorites.yaml", "slow.yaml"):
        (tmp_path / "config" / name).write_text((REPO / "config" / name).read_text("utf-8"),
                                                encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", Path("config"))
    monkeypatch.setattr(config_mod, "load_dotenv", lambda *a, **k: False)
    for key in ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "TRADEBOT_NOTIFY", "TRADEBOT_NTFY_TOPIC"):
        monkeypatch.delenv(key, raising=False)
    days, closes = market(700, date(2022, 1, 3))
    rising = closes[:-8] + [closes[-9] * (1 + 0.001 * i) for i in range(8)]   # 끝까지 오르는 장
    data = dict.fromkeys(("QQQ", "QLD"), (days, rising))
    data["^VIX"] = (days, [15.0] * 700)
    data["^IRX"] = (days, [4.0] * 700)
    source = FakeSource(data)
    monkeypatch.setattr(prices, "default_source", lambda name="yahoo": source)
    app = UiApp()
    app.slow_now_fn = lambda: after_close(days[-1])           # 가짜 시장의 마지막 날 장이 끝난 뒤
    httpd = make_server(app, 0)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    yield app, Api(httpd.server_address[1]), httpd.RequestHandlerClass, source, (days, closes)
    httpd.shutdown()
    httpd.server_close()
    app.shutdown()


def run_check(app, api):
    from test_ui import wait_for

    assert api.post("/api/slow/check")[1] == {"started": True}
    wait_for(lambda: app.slow_task.snapshot()["state"] != "running")
    return app.slow_task.snapshot()


def test_slow_screen_shows_state_size_and_tasks(served_slow):
    app, api, _handler, source, _market = served_slow
    status, body = api.get("/api/slow")
    assert status == 200 and body["pairs"][0]["trend"] is None and body["commitment"] is None
    assert body["tasks"] == [] and body["pairs"][0]["past"] is None      # 아직 가격이 없다
    assert [j["status"] for j in body["steps"]] == ["current", "locked", "locked", "locked",
                                                    "locked"]
    assert body["mode"] == "practice" and body["follow"] is None and body["mismatches"] == []
    assert api.post("/api/slow/size", {"total": 10_000_000, "max_loss": 2_000_000})[0] == 400
    done = run_check(app, api)
    assert done["state"] == "done" and "할 일은 없어요" in done["message"]   # 크기를 안 정했다
    body = api.get("/api/slow")[1]
    pair = body["pairs"][0]
    assert pair["trend"]["state"] == "hold" and pair["trend"]["text"] == "들고 있기"
    assert pair["trend"]["gap"] > 0 and pair["panic"]["state"] == "none"
    assert pair["past"]["periods"][0]["max_drawdown"] < 0 and pair["past"]["worst"]["since"]
    # 크기: 넘는 것은 거절, 맞는 것은 저장
    status, err = api.post("/api/slow/size", {"total": 10_000_000, "max_loss": 1000,
                                              "trend_weight": 0.9})
    assert status == 400 and "견딜 손실" in err["error"]
    assert api.post("/api/slow/size", {"total": "많이", "max_loss": 1})[0] == 400
    status, saved = api.post("/api/slow/size", {"total": 10_000_000, "max_loss": 500_000,
                                                "trend_weight": 0.02, "pledge": "끝까지 간다"})
    assert status == 200 and saved["applied"] is True and saved["trend_weight"] == 0.02
    body = api.get("/api/slow")[1]
    c = body["commitment"]
    assert c["trend_amount"] == 200_000 and c["pledge"] == "끝까지 간다" and c["worst_loss"] > 0
    assert [j["status"] for j in body["steps"]][:3] == ["done", "done", "current"]
    assert api.post("/api/slow/read")[1] == {"mode": "practice"}        # 지난 성적표를 읽었다
    steps = api.get("/api/slow")[1]["steps"]
    assert [j["status"] for j in steps] == ["done", "done", "done", "current", "locked"]
    # 연습인지 직접 하는지는 사람이 정한다. 프로그램이 넘겨 주지 않는다
    assert api.post("/api/slow/mode", {"mode": "live"})[0] == 400
    from test_ui import wait_for

    idle = lambda: app.slow_task.snapshot()["state"] != "running"       # noqa: E731
    assert api.post("/api/slow/mode", {"mode": "real"})[1] == {"mode": "real"}
    wait_for(idle)                                    # 바꾸면 할 일을 다시 만들려고 스스로 점검한다
    body = api.get("/api/slow")[1]
    assert body["steps"][3]["status"] == "done" and body["steps"][4]["status"] == "current"
    assert [t["headline"] for t in body["tasks"]] == ["QLD 를 약 20만원어치 사세요"]
    assert api.post("/api/slow/mode", {"mode": "practice"})[1] == {"mode": "practice"}
    wait_for(idle)
    # 직접 하던 때의 대기 중인 일은 거두고, 연습의 할 일을 새로 만든다
    tasks = api.get("/api/slow")[1]["tasks"]
    assert len(tasks) == 1 and tasks[0]["mode"] == "practice"
    assert "할 일은 없어요" in run_check(app, api)["message"]
    assert [t["headline"] for t in tasks] == ["QLD 를 약 20만원어치 사세요"]
    # '했어요'
    assert api.post("/api/slow/task", {"id": 999, "status": "done"})[0] == 400
    assert api.post("/api/slow/task", {"id": tasks[0]["id"], "status": "sold"})[0] == 400
    status, marked = api.post("/api/slow/task", {"id": tasks[0]["id"], "status": "done",
                                                 "price": 101.5, "qty": 2})
    assert status == 200 and marked["status"] == "done"
    body = api.get("/api/slow")[1]
    assert body["tasks"] == [] and body["recent"][0]["status"] == "done"
    assert body["pairs"][0]["holding"]["trend"] is True
    # 가격을 받지 못하면 점검이 실패로 끝나고 문장으로 알린다
    source.fail = {"QQQ"}
    failed = run_check(app, api)
    assert failed["state"] == "error" and "점검하지 못했어요" in failed["message"]


def test_a_skipped_task_is_listed_and_can_be_reopened_from_the_screen(served_slow):
    app, api, _handler, _source, _ = served_slow
    run_check(app, api)
    api.post("/api/slow/size", {"total": 10_000_000, "max_loss": 500_000, "trend_weight": 0.02})
    assert "할 일 1개" in run_check(app, api)["message"]
    task = api.get("/api/slow")[1]["tasks"][0]
    assert api.post("/api/slow/task", {"id": task["id"], "status": "skipped"})[0] == 200
    assert "할 일은 없어요" in run_check(app, api)["message"]          # 날마다 다시 만들지 않는다
    body = api.get("/api/slow")[1]
    assert body["tasks"] == [] and [t["id"] for t in body["declined"]] == [task["id"]]
    status, back = api.post("/api/slow/task", {"id": task["id"], "status": "reopen"})
    assert status == 200 and back["status"] == "pending"
    body = api.get("/api/slow")[1]
    assert [t["id"] for t in body["tasks"]] == [task["id"]] and body["declined"] == []
    assert body["tasks"][0]["late"] is True
    assert api.post("/api/slow/task", {"id": task["id"], "status": "reopen"})[0] == 400


def test_size_can_only_be_changed_on_the_computer(served_slow):
    app, api, handler, _source, _ = served_slow
    run_check(app, api)
    handler.force_remote = True                                # 다른 기기에서 온 요청처럼
    handler.access.phone = True
    api.post("/api/login", {"code": handler.access.code})
    cookie = {"Cookie": api.headers["Set-Cookie"].split(";")[0]}
    status, body = api.post("/api/slow/size", {"total": 10_000_000, "max_loss": 500_000},
                            headers=cookie)
    assert status == 403 and "컴퓨터" in body["error"]
    assert api.post("/api/slow/mode", {"mode": "real"}, headers=cookie)[0] == 403
    status, body = api.get("/api/slow", headers=cookie)       # 보기는 된다
    assert status == 200 and body["remote"] is True


# ---- 따라가기 기록 ----------------------------------------------------------------
def stored_market(conn, double_hold: bool = True) -> tuple[list[date], list[float], list[float]]:
    """market() 의 가격을 저장한다. QLD 는 QQQ 의 정확히 2배로 움직이는 가상 종목."""
    days, closes = market()
    hold = [100.0]
    for i in range(1, len(closes)):
        hold.append(hold[-1] * (1 + 2 * (closes[i] / closes[i - 1] - 1)))
    fear = [35.0 if i >= 317 else 15.0 for i in range(len(days))]
    for symbol, values in (("QQQ", closes), ("QLD", hold if double_hold else closes),
                           ("^VIX", fear)):
        rows = [prices.DayPrice(d, v, v) for d, v in zip(days, values, strict=True)]
        prices.store(conn, symbol, rows, "fake")
    conn.commit()
    return days, closes, hold


def promise(conn, start: date, trend: float = 0.25, panic: float = 0.0,
            max_loss: float = 2_000_000) -> sizing.Commitment:
    cur = conn.execute(
        "INSERT INTO slow_commitments(effective_from, total_amount, max_loss, trend_weight, "
        "panic_weight, pledge) VALUES (?,?,?,?,?,?)",
        (start.isoformat(), 10_000_000, max_loss, trend, panic, "끝까지 간다"))
    conn.commit()
    return sizing.Commitment(cur.lastrowid, start, 10_000_000, max_loss, trend, panic,
                             "끝까지 간다")


def test_rule_track_buys_at_the_close_after_the_start_and_follows_the_rule(conn):
    days, _closes, hold = stored_market(conn)
    c = promise(conn, days[300])
    f = track.follow(conn, CFG, PAIR, c)
    assert f["since"] == days[300] and f["days"] == 20
    load = lambda s: prices.load(conn, s)                               # noqa: E731
    rule = track.rule_track(CFG, PAIR, c, load("QQQ"), load("QLD"), load("QQQ"), load("^VIX"))
    assert rule[0].value == 10_000_000                                  # 시작한 날은 아직 현금
    cost = CFG.switch_cost
    bought = 2_500_000 * (1 - cost) * hold[301] / hold[300]             # 300일 종가에 사서 하루 뒤
    assert rule[1].value == pytest.approx(7_500_000 + bought)
    # 규칙이 현금으로 바뀐 다음 날 종가에 팔고(비용은 그 다음 날 빠진다), 그 뒤로는 움직이지 않는다
    states = history.trend_states(load("QQQ"), CFG.trend)
    flip = next(i for i in range(300, 320) if states[i] == rules.CASH)
    sold = 7_500_000 + (rule[flip + 1 - 300].value - 7_500_000) * (1 - cost)
    assert flip + 2 < 320 and rule[-1].value == pytest.approx(sold)
    assert rule[flip + 2 - 300].value == pytest.approx(sold)
    assert f["rule"].drawdown < 0 and f["rule"].value < 10_000_000
    # 아무것도 하지 않은 내 기록은 그대로다
    assert f["mine"].value == 10_000_000 and f["mine"].drawdown == 0.0
    assert [m["month"] for m in f["monthly"]] == sorted({d.isoformat()[:7] for d in days[300:]})
    assert f["monthly"][-1]["mine"] == 0.0 and f["monthly"][-1]["rule"] < 0


def test_my_track_only_counts_what_was_marked_done(conn):
    days, _closes, hold = stored_market(conn)
    c = promise(conn, days[300])
    r = daily.evaluate(conn, CFG, PAIR)                                 # 저장된 가격으로 점검
    assert r.day == days[319]
    # 규칙대로 한 사람: 300일째 점검의 할 일을 제때(301일째 종가) 하고, 팔라는 일도 제때 한다
    buy = ledger._add(conn, PAIR.name, "trend", "buy", "QLD", 2_500_000, days[300], days[301],
                      "처음")
    ledger.mark(conn, buy.id, "done", days[301])
    load = lambda s: prices.load(conn, s)                               # noqa: E731
    mine = track.my_track(conn, CFG, PAIR, c, load("QQQ"), load("QLD"), load("QQQ"))
    cost = CFG.switch_cost
    assert mine[1].value == 10_000_000                                  # 301일 종가에 샀다
    held = 2_500_000 * (1 - cost) * hold[302] / hold[301]
    assert mine[2].value == pytest.approx(7_500_000 + held)
    # 끝까지 팔지 않으면 급락을 그대로 맞는다 (규칙대로였다면보다 나쁘다)
    f = track.follow(conn, CFG, PAIR, c)
    assert f["mine"].value < f["rule"].value and f["mine"].drawdown < f["rule"].drawdown
    # 늦게 적은 일은 적은 날의 전 거래일 종가로 본다
    sell = ledger._add(conn, PAIR.name, "trend", "sell", "QLD", None, days[314], days[315], "팔기")
    ledger.mark(conn, sell.id, "done", days[318])
    task = next(t for t in ledger.tasks(conn, "done") if t.id == sell.id)
    assert track.trade_index(task, tuple(days)) == 317
    after = track.my_track(conn, CFG, PAIR, c, load("QQQ"), load("QLD"), load("QQQ"))
    sold = 7_500_000 + (after[317 - 300].value - 7_500_000) * (1 - cost)
    assert after[-1].value == pytest.approx(sold)                       # 판 뒤로는 움직이지 않는다
    # 가격이 아직 없는 날의 일은 가격이 들어올 때까지 반영하지 않는다
    late = ledger._add(conn, PAIR.name, "trend", "buy", "QLD", 2_500_000, days[319],
                       days[319] + timedelta(days=3), "다시")
    ledger.mark(conn, late.id, "done", days[319] + timedelta(days=3))
    assert track.trade_index(next(t for t in ledger.tasks(conn, "done") if t.id == late.id),
                             tuple(days)) is None


def test_holding_while_the_rule_says_cash_asks_to_sell_even_without_a_fresh_change(conn):
    days, _closes, _hold = stored_market(conn)
    r = daily.evaluate(conn, CFG, PAIR)                                 # 처음 점검: 이미 현금 상태
    assert r.trend.state == rules.CASH and r.trend_changed == []
    buy = ledger._add(conn, PAIR.name, "trend", "buy", "QLD", 2_500_000, days[300], days[301],
                      "처음")
    ledger.mark(conn, buy.id, "done", days[301])
    new = ledger.plan(conn, CFG, r, commitment())
    assert [(t.action, t.late) for t in new] == [("sell", False)]
    assert "아직 팔지 않았어요" in new[0].reason


def test_changing_the_size_starts_a_new_record(conn):
    days, _closes, _hold = stored_market(conn)
    first = promise(conn, days[290])
    assert track.follow(conn, CFG, PAIR, first)["days"] == 30
    second = promise(conn, days[310], trend=0.10)
    f = track.follow(conn, CFG, PAIR, second)
    assert f["since"] == days[310] and f["days"] == 10
    assert track.follow(conn, CFG, PAIR, None) is None
    future = sizing.Commitment(9, days[319] + timedelta(days=5), 1e7, 1e6, 0.1, 0.0, "")
    assert track.follow(conn, CFG, PAIR, future) is None                # 아직 거래일이 없다


# ---- 규칙 대조, 견딜 손실, 하락 중의 변경 ---------------------------------------------
def test_audit_finds_days_where_the_record_no_longer_matches_the_prices(conn):
    days, closes, _hold = stored_market(conn)
    daily.evaluate(conn, CFG, PAIR)
    assert audit.recheck(conn, CFG, PAIR) == []
    # 그날의 가격이 나중에 고쳐졌다: 마지막 날이 사실은 크게 올랐던 것으로 바뀜
    fixed = [*closes[:-1], closes[-9] * 1.5]
    prices.store(conn, "QQQ", [prices.DayPrice(d, v, v) for d, v in zip(days, fixed, strict=True)],
                 "fake")
    found = audit.recheck(conn, CFG, PAIR)
    assert sorted((m.day, m.rule, m.recorded, m.recomputed) for m in found) == [
        (days[319], "panic_week", "signal", "none"), (days[319], "trend", "cash", "hold")]
    title, body = runner.audit_notice(next(m for m in found if m.rule == "trend"))
    assert title.startswith("[확인 필요]") and "'현금으로 있기'로 기록했는데" in body
    assert audit.recheck(conn, CFG, PAIR, last_days=0) == []


def test_check_alerts_once_when_the_bearable_loss_is_reached(conn, monkeypatch):
    days, _closes, _hold = stored_market(conn)
    promise(conn, days[300], trend=0.5, max_loss=300_000)               # 절반을 넣고 30만원까지
    buy = ledger._add(conn, PAIR.name, "trend", "buy", "QLD", 5_000_000, days[300], days[301],
                      "처음")
    ledger.mark(conn, buy.id, "done", days[301])
    monkeypatch.setattr(sizing, "current", lambda conn, today: sizing._row(conn.execute(
        "SELECT * FROM slow_commitments ORDER BY id DESC LIMIT 1").fetchone()))
    src = source_upto(320)
    src.data["QLD"] = (days, [r.adj_close for r in _stored(conn, "QLD")])
    out = runner.run(conn, CFG, src, after_close(days[319]), days[319])
    titles = [t for t, _ in out.notices]
    assert "[확인 필요] 견딜 손실로 정한 금액에 닿았어요" in titles
    body = next(b for t, b in out.notices if "견딜 손실" in t)
    assert "팔라고 하지 않아요" in body and "끝까지 간다" in body and "300,000원" in body
    again = runner.run(conn, CFG, src, after_close(days[319]), days[319])
    assert all("견딜 손실" not in t for t, _ in again.notices)          # 같은 약속에는 한 번만
    # 내려와 있는 동안에는 크기를 늘릴 수 없다. 줄이는 것은 된다
    down = runner.drawdown_now(conn, CFG, days[319])
    assert down < -runner.DRAWDOWN_BLOCK
    with pytest.raises(sizing.SizingError) as err:
        sizing.commit(conn, WORST, days[319], total=10_000_000, max_loss=8_000_000,
                      trend_weight=0.6, drawdown=down)
    assert "내려와 있는 동안에는" in str(err.value)
    small = sizing.commit(conn, WORST, days[319], total=10_000_000, max_loss=300_000,
                          trend_weight=0.03, drawdown=down)
    assert small.effective_from == days[319]


def _stored(conn, symbol: str) -> list[prices.DayPrice]:
    return [prices.DayPrice(date.fromisoformat(r[0]), r[1], r[1]) for r in conn.execute(
        "SELECT day, adj_close FROM slow_prices WHERE symbol = ? ORDER BY day", (symbol,))]


def test_practice_mode_is_the_default_and_can_be_switched(conn):
    assert runner.mode(conn) == "practice"
    assert runner.mark_set(conn, "mode", "real") is True and runner.mode(conn) == "real"
    assert runner.mark_set(conn, "mode", "practice") is False and runner.mode(conn) == "practice"
    assert runner.mark_get(conn, "none") is None


# ---- 정해 둔 시각의 자동 점검 ---------------------------------------------------------
def test_scheduled_check_runs_once_a_day_after_the_set_time(served_slow):
    from test_ui import wait_for

    app, _api, _handler, _source, _market = served_slow
    kst = timezone(timedelta(hours=9))
    early = datetime(2026, 12, 14, 7, 0, tzinfo=kst)
    assert app.slow_due(early) is False and app.slow_tick(early) is False     # 아직 07:30 전
    morning = datetime(2026, 12, 14, 7, 31, tzinfo=kst)
    assert app.slow_tick(morning) is True
    wait_for(lambda: app.slow_task.snapshot()["state"] != "running")
    assert app.slow_task.snapshot()["state"] == "done"
    assert app.slow_tick(datetime(2026, 12, 14, 9, 0, tzinfo=kst)) is False  # 오늘은 이미 했다
    # 며칠 꺼 두었다가 낮에 켜면 그때 한 번 한다
    assert app.slow_tick(datetime(2026, 12, 17, 13, 0, tzinfo=kst)) is True
    wait_for(lambda: app.slow_task.snapshot()["state"] != "running")
    app.demo = True
    assert app.slow_due(datetime(2026, 12, 18, 13, 0, tzinfo=kst)) is False  # 데모에서는 안 한다


def test_a_failed_scheduled_check_is_retried_and_reported_once(served_slow):
    from test_ui import wait_for

    app, _api, _handler, source, (days, _closes) = served_slow
    sent: list[str] = []
    app.notifier.submit = lambda kind, title, body, link=None: sent.append(title) or True
    kst = timezone(timedelta(hours=9))

    def tick(hour: int, minute: int) -> bool:
        started = app.slow_tick(datetime(2026, 12, 14, hour, minute, tzinfo=kst))
        wait_for(lambda: app.slow_task.snapshot()["state"] != "running")
        return started

    source.fail = {"QQQ"}                                   # 가격을 받지 못하는 아침
    assert tick(7, 31) is True and app.slow_task.snapshot()["state"] == "error"
    assert sent == ["[확인 필요] 오늘 자동 점검을 끝내지 못했어요"]
    assert tick(7, 45) is False                             # 30분 안에는 다시 하지 않는다
    assert tick(8, 2) is True and len(sent) == 1            # 다시 해 보지만 알림은 하루 한 번
    # 가격은 받았지만 나와 있어야 하는 종가가 아직 없다: 이것도 끝난 것으로 치지 않는다
    source.fail = set()
    app.slow_now_fn = lambda: after_close(days[-1] + timedelta(days=7))
    assert tick(8, 40) is True
    assert "아직 다 들어오지 않았어요" in app.slow_task.snapshot()["message"]
    assert app.load_state().get("slow_auto_day") is None
    app.slow_now_fn = lambda: after_close(days[-1])         # 이제 제대로 된다
    assert tick(9, 15) is True and app.slow_task.snapshot()["state"] == "done"
    assert app.load_state()["slow_auto_day"] == "2026-12-14" and len(sent) == 1
    assert tick(10, 0) is False


# ---- 다시 점검하며 찾은 것들 -----------------------------------------------------------
def test_us_calendar_skips_the_scheduled_market_holidays():
    from puddle_trader.slow import calendar

    assert date(2026, 4, 3) in calendar.us_holidays(2026)             # 성금요일
    assert date(2026, 11, 26) in calendar.us_holidays(2026)           # 추수감사절
    assert date(2022, 6, 20) in calendar.us_holidays(2022)            # 일요일의 준틴스는 월요일로
    assert date(2021, 6, 18) not in calendar.us_holidays(2021)        # 2022년부터 쉰다
    assert calendar.is_market_day(date(2021, 12, 31))                 # 토요일의 새해는 안 옮긴다
    assert calendar.next_market_day(date(2026, 12, 24)) == date(2026, 12, 28)    # 성탄절·주말
    assert calendar.next_market_day(date(2026, 12, 24), "weekdays") == date(2026, 12, 25)
    # 지금 종가가 나와 있어야 하는 가장 최근 거래일 (뉴욕 16:20 이 지나야 오늘)
    utc = timezone.utc
    assert calendar.last_finished_day(datetime(2026, 12, 11, 21, 30, tzinfo=utc)) == date(
        2026, 12, 11)
    assert calendar.last_finished_day(datetime(2026, 12, 11, 21, 10, tzinfo=utc)) == date(
        2026, 12, 10)
    assert calendar.last_finished_day(datetime(2026, 12, 14, 3, 0, tzinfo=utc)) == date(
        2026, 12, 11)                                                 # 일요일 밤(뉴욕)
    assert calendar.last_finished_day(datetime(2026, 12, 14, 3, 0, tzinfo=utc), "weekdays") is None


def test_check_says_when_the_latest_close_has_not_arrived(conn):
    us = SlowConfig(pairs=(PAIR,))                                     # 미국 달력
    days, _ = market()
    late = after_close(days[319] + timedelta(days=7))
    res = daily.check(conn, us, source_upto(320), late)
    assert res.ok and res.incomplete
    assert "종가가 아직 들어오지 않았어요" in "\n".join(daily.sentences(res, us))


def test_a_day_without_the_fear_index_is_judged_again_later(conn):
    """공포 지수가 늦게 들어온 날을 '신호 없음'으로 굳혀 버리면 그날의 신호를 영영 놓친다."""
    days, _ = market()
    daily.check(conn, CFG, source_upto(317), after_close(days[316]))
    src = source_upto(318)                                             # 318번째 날이 신호의 날
    src.data["^VIX"] = (days[:317], src.data["^VIX"][1][:317])    # 그날의 공포 지수가 아직 없다
    res = daily.check(conn, CFG, src, after_close(days[317]))
    r = res.pairs[0]
    assert res.incomplete and r.panic_days == [] and r.panic.vix is None
    recorded = lambda: [row[0] for row in conn.execute(               # noqa: E731
        "SELECT day FROM slow_signals WHERE rule = ? ORDER BY day", (daily.PANIC,))]
    assert days[317].isoformat() not in recorded()                     # 적지 않고 남겨 둔다
    # 하루 뒤에 점검해도 그날 것부터 다시 계산해서 신호를 찾는다
    r = daily.check(conn, CFG, source_upto(319), after_close(days[318])).pairs[0]
    assert r.panic_days[0] == days[317] and days[317].isoformat() in recorded()
    new = ledger.plan(conn, CFG, r, commitment(trend=0.0, panic=0.10))
    assert [(t.action, t.signal_day) for t in new] == [("buy", r.panic_days[-1])]


def test_a_skipped_task_is_not_made_again_until_the_rule_changes(conn):
    days, _ = market()
    c = commitment()
    buy = ledger.plan(conn, CFG, checked(conn, 312), c)[0]
    ledger.mark(conn, buy.id, "skipped", days[312])
    assert ledger.plan(conn, CFG, checked(conn, 313), c) == []         # 날마다 다시 묻지 않는다
    assert ledger.plan(conn, CFG, checked(conn, 314), c) == []
    assert [t.id for t in ledger.declined(conn)] == [buy.id]
    # 마음이 바뀌면 되돌릴 수 있다 (늦은 일로 표시된다)
    back = ledger.reopen(conn, CFG, buy.id)
    assert back.status == "pending" and back.late and ledger.declined(conn) == []
    with pytest.raises(ValueError):
        ledger.reopen(conn, CFG, buy.id)                               # 이미 열려 있다
    ledger.mark(conn, buy.id, "skipped", days[313])
    # 규칙이 한 번 현금으로 갔다가 돌아오면 새 신호다: 다시 만든다
    conn.execute("UPDATE slow_signals SET state = 'cash' WHERE rule = 'trend' AND day = ?",
                 (days[313].isoformat(),))
    again = ledger.plan(conn, CFG, checked(conn, 315), c)
    assert [(t.action, t.status) for t in again] == [("buy", "pending")] and again[0].id != buy.id
    with pytest.raises(ValueError) as err:
        ledger.reopen(conn, CFG, buy.id)                               # 그 뒤에 다른 일이 생겼다
    assert "다른 일" in str(err.value)
    # 규칙이 현금으로 바뀐 뒤에는 사라는 일을 되돌릴 수 없다
    ledger.mark(conn, again[0].id, "skipped", days[315])
    ledger.plan(conn, CFG, checked(conn, 320), c)
    with pytest.raises(ValueError) as err:
        ledger.reopen(conn, CFG, again[0].id)
    assert "현금으로 있기" in str(err.value)


def test_panic_sell_is_counted_from_the_market_day_of_the_buy(conn):
    """미국장은 한국 날짜로 다음 날 아침에 끝난다. 그때 '했어요'를 눌러도 하루 늦지 않는다."""
    days, closes = market()
    c = commitment(trend=0.0, panic=0.10)
    buy = ledger.plan(conn, CFG, checked(conn, 318), c)[0]
    assert buy.due_day == days[318]
    ledger.mark(conn, buy.id, "done", days[318] + timedelta(days=1))   # 다음 날 아침에 적었다
    more = weekdays(days[0], 324)
    full = FakeSource({
        "QQQ": (more[:323], (closes + [closes[-1]] * 4)[:323]),
        "QLD": (more[:323], (closes + [1.0] * 4)[:323]),
        "^VIX": (more[:323], [15.0] * 323), "^IRX": (more[:323], [4.0] * 323)})
    r = daily.check(conn, CFG, full, after_close(more[322])).pairs[0]
    assert r.day == more[322]                                          # 산 날(318) 뒤 4거래일
    sell = ledger.plan(conn, CFG, r, c)
    assert [(t.action, t.late, t.due_day) for t in sell] == [("sell", False, more[323])]
    # 팔지 않겠다고 적으면 날마다 다시 묻지 않는다. 들고 있는 것으로 남는다
    ledger.mark(conn, sell[0].id, "skipped", more[323])
    assert ledger.plan(conn, CFG, r, c) == []
    assert ledger.holding(conn, PAIR.name, "panic") is not None


def test_setting_a_pocket_to_zero_still_asks_to_sell_what_is_held(conn):
    days, _ = market()
    buy = ledger.plan(conn, CFG, checked(conn, 312), commitment())[0]
    ledger.mark(conn, buy.id, "done", days[312])
    zero = commitment(trend=0.0)
    sell = ledger.plan(conn, CFG, checked(conn, 313), zero)            # 규칙은 여전히 들고 있기
    assert [(t.action, t.symbol) for t in sell] == [("sell", "QLD")]
    assert "크기를 0으로" in sell[0].reason
    ledger.mark(conn, sell[0].id, "skipped", days[313])
    assert ledger.plan(conn, CFG, checked(conn, 314), zero) == []      # 다시 묻지 않는다
    # 사기 전에 0으로 줄이면 사라는 일을 거둔다
    ledger.mark(conn, ledger.reopen(conn, CFG, sell[0].id).id, "done", days[314])
    again = ledger.plan(conn, CFG, checked(conn, 315), commitment())[0]
    assert again.action == "buy"
    assert ledger.plan(conn, CFG, checked(conn, 316), zero) == []
    row = next(t for t in ledger.tasks(conn) if t.id == again.id)
    assert row.status == "superseded" and "0으로" in row.note


def test_my_track_keeps_a_position_bought_before_the_size_was_changed(conn):
    days, _closes, hold = stored_market(conn)
    promise(conn, days[290])
    buy = ledger._add(conn, PAIR.name, "trend", "buy", "QLD", 2_500_000, days[290], days[291],
                      "처음")
    ledger.mark(conn, buy.id, "done", days[291])
    second = promise(conn, days[310], trend=0.10)                 # 들고 있는 채로 크기를 줄였다
    load = lambda s: prices.load(conn, s)                               # noqa: E731
    mine = track.my_track(conn, CFG, PAIR, second, load("QQQ"), load("QLD"), load("QQQ"))
    assert mine[0].value == 10_000_000
    held = 1_000_000 * (1 - CFG.switch_cost) * hold[311] / hold[310]
    assert mine[1].value == pytest.approx(9_000_000 + held)            # 새 구간에서도 들고 있다


def test_only_the_first_pair_is_used(tmp_path, monkeypatch):
    raw = __import__("yaml").safe_load((REPO / "config" / "slow.yaml").read_text("utf-8"))
    raw["pairs"].append({"name": "S&P500", "signal": "SPY", "hold": "SSO", "leverage": 2})
    cfg = SlowConfig.from_dict(raw)
    assert [p.name for p in cfg.pairs] == ["나스닥100"] and cfg.extra_pairs == ("S&P500",)
    res = daily.CheckResult(ok=True)
    assert "첫 번째만 점검해요 (S&P500" in "\n".join(daily.sentences(res, cfg))
    # 짝이 하나도 없으면 명령이 문장으로 알려 주고 끝난다
    from puddle_trader.cli import app as cli_app

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "slow.yaml").write_text("pairs: []\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", Path("config"))
    for args in (["slow", "size"], ["slow", "check"]):
        out = CliRunner().invoke(cli_app, args)
        assert out.exit_code == 1 and "pairs" in out.output


def test_a_task_left_undone_is_reminded_once_and_then_only_shown(conn, monkeypatch):
    days, _ = market()
    monkeypatch.setattr(sizing, "current", lambda conn, today: commitment())

    def run(k: int) -> runner.Outcome:
        return runner.run(conn, CFG, source_upto(k), after_close(days[k - 1]), days[k - 1])

    first = run(312)
    assert [t for t, _ in first.notices] == ["[연습 · 할 일 있음] QLD 를 약 250만원어치 사세요"]
    task = first.new_tasks[0]
    assert task.due_day == days[312]
    second = run(313)                                                  # 해야 하는 날이 지났다
    assert [t for t, _ in second.notices] == ["[연습 · 밀린 할 일] QLD 를 약 250만원어치 사세요"]
    assert "다시 알리지 않고" in second.notices[0][1] and second.waiting[0].id == task.id
    assert run(314).notices == []                                      # 그 뒤로는 화면에만
    runner.mark_set(conn, "mode", "real")
    assert runner.remind_notice(task, practice=False)[0].startswith("[밀린 할 일]")


# ---- 독립 검토가 찾은 것들 -------------------------------------------------------------
def test_shrinking_the_size_does_not_clear_the_drawdown_or_the_loss_so_far(conn):
    """크기를 조금 줄이는 것만으로 '하락 중에는 늘릴 수 없다'가 풀리면 안 된다."""
    days, _closes, _hold = stored_market(conn)
    first = promise(conn, days[300], trend=0.5, max_loss=800_000)
    buy = ledger._add(conn, PAIR.name, "trend", "buy", "QLD", 5_000_000, days[300], days[301],
                      "처음")
    ledger.mark(conn, buy.id, "done", days[301])
    before = track.follow(conn, CFG, PAIR, first)
    assert before["mine"].drawdown < -runner.DRAWDOWN_BLOCK and before["carried_loss"] == 0
    lost = runner.lost_now(first, before)
    assert lost > 800_000                                              # 견딜 손실을 넘었다
    # 마지막 날에 3% 로 줄인다: 새 기록이지만 하락과 잃은 금액은 이어받는다
    small = promise(conn, days[319], trend=0.03, max_loss=800_000)
    after = track.follow(conn, CFG, PAIR, small)
    assert after["days"] == 1 and after["mine"].value == 10_000_000
    assert after["mine"].drawdown == pytest.approx(before["mine"].drawdown, abs=0.02)
    assert after["carried_loss"] > 700_000 and runner.lost_now(small, after) >= 800_000
    down = after["mine"].drawdown
    with pytest.raises(sizing.SizingError) as err:
        sizing.commit(conn, WORST, days[319], total=10_000_000, max_loss=8_000_000,
                      trend_weight=0.6, drawdown=down)
    assert "내려와 있는 동안에는" in str(err.value)
    # 연습과 직접을 바꾸면 그날부터 완전히 새로 센다 (연습의 손익은 실제가 아니다)
    runner.set_mode(conn, "real", days[319])
    fresh = track.follow(conn, CFG, PAIR, small)
    assert fresh["carried_loss"] == 0 and fresh["mine"].drawdown == 0


def test_editing_only_the_pledge_keeps_the_record_and_weights_are_not_rounded_up(conn):
    c = sizing.commit(conn, WORST, TODAY, total=10_000_000, max_loss=2_000_000,
                      trend_weight=0.125)
    same = sizing.commit(conn, WORST, TODAY, total=10_000_000, max_loss=2_000_000,
                         trend_weight=0.125, pledge="문장만 고쳤다")
    assert same.id == c.id and same.effective_from == TODAY and same.pledge == "문장만 고쳤다"
    assert conn.execute("SELECT COUNT(*) FROM slow_commitments").fetchone()[0] == 1
    assert sizing.current(conn, TODAY).pledge == "문장만 고쳤다"
    # 화면은 12.5 를 그대로 보여 준다. 13 으로 올려 보내면 늘리는 변경이 된다
    grown = sizing.commit(conn, WORST, TODAY, total=10_000_000, max_loss=2_000_000,
                          trend_weight=0.13)
    assert grown.effective_from > TODAY


def test_a_pending_buy_follows_a_size_change(conn):
    days, _ = market()
    big = commitment()
    buy = ledger.plan(conn, CFG, checked(conn, 312), big)[0]
    assert buy.amount == 2_500_000
    small = commitment(trend=0.05)
    notes = runner.size_changed(conn, CFG, big, small, TODAY)          # 화면에서 줄인 직후
    assert notes == ["대기 중인 할 일의 금액을 바꿨어요: QLD 를 약 50만원어치 사세요"]
    row = ledger.tasks(conn, "pending")[0]
    assert row.id == buy.id and row.amount == 500_000 and "전에는 약 250만원" in row.note
    # 점검이 맞출 때는 새 금액으로 다시 알린다
    again = ledger.plan(conn, CFG, checked(conn, 313), big)
    assert [(t.id, t.amount) for t in again] == [(buy.id, 2_500_000)]
    assert "금액이 달라졌어요" in ledger.notice(again[0])[1]
    # 들고 있는 채로 줄이면, 줄인 만큼은 직접 팔아야 한다고 말해 준다
    ledger.mark(conn, buy.id, "done", days[312])
    notes = runner.size_changed(conn, CFG, big, small, TODAY)
    assert len(notes) == 1 and "약 200만원어치" in notes[0] and "직접 팔아야" in notes[0]


def test_practice_marks_do_not_become_a_real_position(conn):
    days, _ = market()
    c = commitment()
    buy = ledger.plan(conn, CFG, checked(conn, 312), c)[0]
    ledger.mark(conn, buy.id, "done", days[312])                       # 연습으로 '했어요'
    waiting_sell = ledger.plan(conn, CFG, checked(conn, 320), c)       # 연습의 파는 일이 대기 중
    assert [t.action for t in waiting_sell] == ["sell"]
    assert runner.set_mode(conn, "real", days[319]) is True
    assert runner.set_mode(conn, "real", days[319]) is False           # 이미 그 상태다
    assert ledger.tasks(conn, "pending") == []                         # 대기 중이던 일은 거둔다
    assert ledger.holding(conn, PAIR.name, "trend") is None            # 실제로는 든 적이 없다
    assert ledger.plan(conn, CFG, checked(conn, 320), c) == []         # 규칙은 현금: 팔 것이 없다
    with pytest.raises(ValueError):
        ledger.reopen(conn, CFG, buy.id)
    # 연습으로 되돌리면 연습의 기록이 그대로 있다
    runner.set_mode(conn, "practice", days[319])
    assert ledger.holding(conn, PAIR.name, "trend").id == buy.id
    with pytest.raises(ValueError):
        runner.set_mode(conn, "live", days[319])


def test_a_declined_panic_sell_is_not_silent_when_a_new_signal_comes(conn, monkeypatch):
    days, closes = market()
    c = commitment(trend=0.0, panic=0.10)
    monkeypatch.setattr(sizing, "current", lambda conn, today: c)
    buy = ledger.plan(conn, CFG, checked(conn, 318), c)[0]
    ledger.mark(conn, buy.id, "done", days[318])
    more = weekdays(days[0], 324)
    flat = closes + [closes[-1]] * 4
    full = FakeSource({"QQQ": (more, flat), "QLD": (more, flat),
                       "^VIX": (more, [15.0] * 324), "^IRX": (more, [4.0] * 324)})
    out = runner.run(conn, CFG, full, after_close(more[323]), more[323])
    sell = next(t for t in out.new_tasks if t.action == "sell")
    ledger.mark(conn, sell.id, "skipped", more[323])
    # 한참 뒤에 다시 급락해 신호가 난다
    later = weekdays(days[0], 334)
    crash = [*flat, *[flat[-1]] * 5, *[flat[-1] * x for x in (0.97, 0.93, 0.88, 0.84, 0.80)]]
    fear = [15.0] * 329 + [35.0] * 5
    src = FakeSource({"QQQ": (later, crash), "QLD": (later, crash), "^VIX": (later, fear),
                      "^IRX": (later, [4.0] * 334)})
    out = runner.run(conn, CFG, src, after_close(later[333]), later[333])
    assert out.result.pairs[0].panic_days and out.new_tasks == []
    titles = [t for t, _ in out.notices]
    assert titles == ["[확인 필요] 공포 주간 신호가 났지만 할 일을 만들지 않았어요"]
    assert "다시 할 일로" in out.notices[0][1]
    again = runner.run(conn, CFG, src, after_close(later[333]), later[333])
    assert again.notices == []                                         # 신호마다 한 번만


def test_a_size_sell_is_not_blocked_by_an_older_declined_rule_sell(conn):
    days, _ = market()
    c = commitment()
    buy = ledger.plan(conn, CFG, checked(conn, 312), c)[0]
    ledger.mark(conn, buy.id, "done", days[312])
    # 규칙이 판다고 한 일을 거절한 적이 있다 (그 뒤 규칙은 다시 들고 있기)
    old = ledger._add(conn, PAIR.name, "trend", "sell", "QLD", None, days[300], days[301], "예전")
    ledger.mark(conn, old.id, "skipped", days[301])
    sell = ledger.plan(conn, CFG, checked(conn, 313), commitment(trend=0.0))
    assert [(t.action, t.kind) for t in sell] == [("sell", "size")]


def test_the_slow_day_turns_over_after_the_us_close():
    from puddle_trader.slow import calendar

    kst = timezone(timedelta(hours=9))
    assert calendar.slow_day(datetime(2026, 12, 14, 23, 59, tzinfo=kst)) == date(2026, 12, 14)
    # 자정을 넘겨도 미국장이 끝나기 전(한국 시간 07:30 전)에는 아직 어제다
    assert calendar.slow_day(datetime(2026, 12, 15, 0, 5, tzinfo=kst)) == date(2026, 12, 14)
    assert calendar.slow_day(datetime(2026, 12, 15, 7, 29, tzinfo=kst)) == date(2026, 12, 14)
    assert calendar.slow_day(datetime(2026, 12, 15, 7, 30, tzinfo=kst)) == date(2026, 12, 15)
