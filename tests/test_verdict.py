"""과거로 시험의 판정 절차 (backtest/verdict.py)."""
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml
from helpers import bar, day_with_outcome, puddle_prefix, to_api_candles

from puddle_trader.backtest import engine, runner, verdict
from puddle_trader.db import init_db
from puddle_trader.db import repository as repo
from puddle_trader.db.database import connect

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config"


def _cfg(name: str) -> dict:
    return yaml.safe_load((REPO_CONFIG / name).read_text(encoding="utf-8"))


def _weekdays(n: int) -> list[date]:
    out, d = [], date(2026, 3, 2)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


@pytest.fixture
def conn(tmp_path):
    init_db(tmp_path / "t.sqlite")
    c = connect(tmp_path / "t.sqlite")
    yield c
    c.close()


def _fill(conn, outcome_of, symbols=5, days=40, kind="STOCK"):
    """종목 × 거래일만큼 하루치 봉을 넣는다. outcome_of(day_index) → 'win' / 'loss' / ..."""
    for k in range(symbols):
        sid = repo.ensure_symbol(conn, "KR", f"{k + 1:06d}", f"종목{k}", kind)
        for i, day in enumerate(_weekdays(days)):
            repo.upsert_candles(conn, sid, "1m",
                                to_api_candles(day_with_outcome(day, outcome_of(i))))
    conn.commit()


def test_a_rule_that_keeps_winning_passes_and_reports_what_was_checked(conn):
    _fill(conn, lambda i: "win")
    strategy, risk = _cfg("strategy.yaml"), _cfg("risk.yaml")
    res = verdict.evaluate(conn, strategy, risk, need_days=20)
    assert res["verdict"] == "pass" and res["passed_groups"] == ["STOCK"]
    g = res["groups"]["STOCK"]
    assert g["passed"] and g["reasons"] == []
    assert g["trades"] == 60 and g["trade_days"] == 12 and g["test_days"] == 12   # 하루 5건 × 12일
    assert g["positive_rate"] == 1.0 and g["expectancy"] > 0 and g["worst_day"] > 0
    assert g["looks"] == 1 and g["combos"] == 12
    assert g["combo"]["take_profit_rate"] == 0.009            # 고가가 닿는 목표가는 0.9% 뿐이다
    # 이 조합을 설정에 적용했을 때의 지문과 같다
    applied = engine.apply_combo(strategy, g["combo"])
    assert g["rules"] == engine.config_fingerprint(applied, risk)
    assert applied["exit"]["take_profit_2_rate"] == 0.009 and strategy is not applied
    assert engine.combo_patch(g["combo"])["strategy"]["session"] == {"skip_open_minutes": 10}


def test_too_little_history_is_held_and_losing_rules_fail_in_plain_words(conn):
    _fill(conn, lambda i: "loss", symbols=2, days=10)
    strategy, risk = _cfg("strategy.yaml"), _cfg("risk.yaml")
    held = verdict.evaluate(conn, strategy, risk, need_days=20)
    assert held["verdict"] == "hold" and "10일치" in held["reasons"][0]
    _fill(conn, lambda i: "loss")
    res = verdict.evaluate(conn, strategy, risk, need_days=20)
    assert res["verdict"] == "fail" and res["passed_groups"] == []
    reasons = res["groups"]["STOCK"]["reasons"]
    assert "수수료·세금을 빼면 평균적으로 잃었어요" in reasons
    assert all("(" not in r or "우연히" in r or "날마다" in r for r in reasons)   # 숫자·용어 없이


def test_groups_are_judged_separately(conn):
    _fill(conn, lambda i: "win", kind="STOCK")
    for k in range(5):                                             # ETF 는 계속 손절
        sid = repo.ensure_symbol(conn, "KR", f"9{k:05d}", f"ETF{k}", "ETF")
        for day in _weekdays(40):
            repo.upsert_candles(conn, sid, "1m", to_api_candles(day_with_outcome(day, "loss")))
    conn.commit()
    res = verdict.evaluate(conn, _cfg("strategy.yaml"), _cfg("risk.yaml"), need_days=20)
    assert res["verdict"] == "pass" and res["passed_groups"] == ["STOCK"]
    assert res["groups"]["ETF"]["passed"] is False


def test_looking_at_the_same_window_with_other_rules_raises_the_bar(conn):
    _fill(conn, lambda i: "win")
    strategy, risk = _cfg("strategy.yaml"), _cfg("risk.yaml")
    assert verdict.evaluate(conn, strategy, risk, 20)["groups"]["STOCK"]["looks"] == 1
    assert verdict.evaluate(conn, strategy, risk, 20)["groups"]["STOCK"]["looks"] == 1   # 같은 규칙
    other = dict(strategy, backtest=dict(strategy["backtest"], grid=dict(
        strategy["backtest"]["grid"], tp_sl=[[0.009, -0.005], [0.011, -0.005]])))
    assert verdict.evaluate(conn, other, risk, 20)["groups"]["STOCK"]["looks"] == 2
    data, _costs, groups = runner.load_data(conn, strategy.get("costs"))
    looks = verdict.register_looks(conn, data, groups, other["backtest"], "third-rules")
    assert looks["STOCK"]["looks"] == 3 and looks["STOCK"]["alpha"] == pytest.approx(0.10 / 3)
    rows = conn.execute("select passed from verdict_looks order by id").fetchall()
    assert [r[0] for r in rows] == [1, 1, None]


def test_stress_checks_fail_a_rule_that_only_works_under_kind_assumptions(conn):
    # 목표가(100,300)에 딱 닿기만 하고 다시 내려온다. 닿은 것을 체결로 치면 이익이지만,
    # 한 칸 지나쳐야 체결이라고 보면 시간이 다 돼 산 값 아래에서 팔게 된다.
    def bars_for(i):
        day = _weekdays(40)[i]
        bars = puddle_prefix(day)
        bars.append(bar(day, 36, 99300, 99600, 99200, 99500))
        bars.append(bar(day, 37, 99500, 100300, 99400, 99400))
        bars += [bar(day, m, 99300, 99300, 99200, 99300) for m in range(38, 90)]
        return bars
    for k in range(5):
        sid = repo.ensure_symbol(conn, "KR", f"{k + 1:06d}", f"종목{k}", "STOCK")
        for i, _day in enumerate(_weekdays(40)):
            repo.upsert_candles(conn, sid, "1m", to_api_candles(bars_for(i)))
    conn.commit()
    res = verdict.evaluate(conn, _cfg("strategy.yaml"), _cfg("risk.yaml"), need_days=20)
    g = res["groups"]["STOCK"]
    assert g["passed"] is False
    assert "목표가에 딱 닿기만 한 경우를 빼면 남지 않아요" in g["reasons"]


def test_sibling_median_ignores_combos_that_differ_in_more_than_one_way():
    best = {"a": 1, "b": 1}
    rows = [{"combo": {"a": 1, "b": 1}, "in_sample": {"n": 9, "expectancy": 0.01}},
            {"combo": {"a": 2, "b": 1}, "in_sample": {"n": 9, "expectancy": -0.02}},
            {"combo": {"a": 1, "b": 2}, "in_sample": {"n": 9, "expectancy": 0.004}},
            {"combo": {"a": 1, "b": 3}, "in_sample": {"n": 0, "expectancy": 0.0}},   # 거래 없음
            {"combo": {"a": 2, "b": 2}, "in_sample": {"n": 9, "expectancy": 0.5}}]   # 둘 다 다름
    assert runner.sibling_median(rows, best) == pytest.approx(-0.008)
    assert runner.sibling_median(rows[:1], best) is None
