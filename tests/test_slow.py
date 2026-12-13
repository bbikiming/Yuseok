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
from puddle_trader.slow import daily, history, ledger, prices, rules, sizing
from puddle_trader.slow.settings import Pair, SlowConfig

REPO = Path(__file__).resolve().parents[1]
PAIR = Pair("나스닥100", "QQQ", "QLD", 2, "QQQ")
CFG = SlowConfig(pairs=(PAIR,), trend_published=date(2016, 3, 3))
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
    assert "공포 지수를 받지 못했어요" in "\n".join(daily.sentences(res, CFG))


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
    assert changed.rules_hash() != cfg.rules_hash()                # 규칙을 바꾸면 지문이 바뀐다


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
    assert "[할 일 있음] QLD 를 약 50만원어치 사세요" in out.output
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
    # 알림을 켜 둔 상태에서 새 할 일이 생기면 한 번 알린다
    data["QQQ"] = (days, [*closes[:-1], closes[-1] * 0.5])           # 크게 빠져 현금으로 바뀜
    out = runner.invoke(cli.app, ["slow", "check"])
    assert "[할 일 있음] QLD 를 모두 파세요" in out.output
    assert sent == ["[할 일 있음] QLD 를 모두 파세요"]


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
    c = api.get("/api/slow")[1]["commitment"]
    assert c["trend_amount"] == 200_000 and c["pledge"] == "끝까지 간다" and c["worst_loss"] > 0
    # 점검하면 할 일이 생긴다 (규칙은 들고 있기인데 산 적이 없다)
    assert "할 일 1개" in run_check(app, api)["message"]
    tasks = api.get("/api/slow")[1]["tasks"]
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
    status, body = api.get("/api/slow", headers=cookie)       # 보기는 된다
    assert status == 200 and body["remote"] is True
