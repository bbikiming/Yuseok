"""실시간 신호와 확정 봉으로 다시 계산한 신호의 대조 (backtest/compare.py)."""
from datetime import date, datetime, timedelta

import pytest
from helpers import KST, day_with_outcome, to_api_candles

from puddle_trader.backtest.compare import compare_day
from puddle_trader.db import init_db
from puddle_trader.db import repository as repo
from puddle_trader.db.database import connect

DAY = date(2026, 3, 25)


@pytest.fixture
def conn(tmp_path):
    init_db(tmp_path / "t.sqlite")
    c = connect(tmp_path / "t.sqlite")
    for code in ("000001", "000002"):
        sid = repo.ensure_symbol(c, "KR", code, code, "STOCK")
        repo.upsert_candles(c, sid, "1m", to_api_candles(day_with_outcome(DAY, "win")))
    c.commit()
    yield c
    c.close()


def _signal(conn, code, hhmm, entry=None, decision="PAPER_ENTRY"):
    hour, minute = map(int, hhmm.split(":"))
    at = datetime(2026, 3, 25, hour, minute, tzinfo=KST)
    conn.execute("INSERT INTO signals(id, symbol_id, detected_at, strategy, entry_price, "
                 "rule_passed, decision) VALUES (?,?,?,?,?,1,?)",
                 (f"s_{code}_{hhmm}", f"KR:{code}", at.isoformat(), "puddle_rebound", entry,
                  decision))
    conn.commit()


def test_live_signals_are_checked_against_settled_bars(conn):
    # 신호 봉은 09:35. 실시간은 09:36 에 알아챈다. 백테스트 가정 진입가는 99,300 + 한 칸
    _signal(conn, "000001", "09:36", entry=99_500.0)          # 일치. 가정(99,400)보다 100원 비쌈
    _signal(conn, "000002", "09:50", decision="SKIP")         # 확정 봉으로는 신호가 아니다
    res = compare_day(conn, None, DAY)
    assert res["symbols"] == 2 and res["live_signals"] == 2
    assert res["matched"] == 1 and res["precision"] == 0.5
    assert res["only_live"] == [{"symbol_id": "KR:000002",
                                 "at": "2026-03-25T09:50:00+09:00"}]
    # 두 종목 모두 09:35 봉이 그날의 첫 신호다. 000002 는 실시간이 놓쳤다
    assert res["first_signals"] == 2 and res["recall"] == 0.5
    assert res["missed"] == [{"symbol_id": "KR:000002", "at": "2026-03-25T09:36:00+09:00"}]
    assert res["entry_gap"] == pytest.approx(99_500 / 99_400 - 1) and res["entries_compared"] == 1


def test_days_without_bars_or_signals_do_not_pretend_to_agree(conn):
    other = DAY + timedelta(days=1)
    empty = compare_day(conn, None, other)
    assert empty["symbols"] == 0 and empty["precision"] is None and empty["recall"] is None
    repo.ensure_symbol(conn, "KR", "000003", "x", "STOCK")
    _signal(conn, "000003", "09:36", entry=99_400.0)          # 이 종목은 분봉이 없다
    res = compare_day(conn, None, DAY)
    assert res["no_bars"] == ["KR:000003"] and res["matched"] == 0
    assert res["precision"] is None                           # 대조할 수 없으면 비율을 내지 않는다
    assert res["recall"] == 0.0 and len(res["missed"]) == 2
