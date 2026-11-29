"""관심종목 점검 (selection.py): 가격 한 칸의 크기, 1분 거래대금, 레버리지·인버스."""
from datetime import date

import pytest
from helpers import day_with_outcome, to_api_candles

from puddle_trader import selection
from puddle_trader.db import init_db
from puddle_trader.db import repository as repo
from puddle_trader.db.database import connect


def test_tick_size_is_compared_with_the_price():
    assert selection.tick_rate(100_000) == pytest.approx(0.001)        # 100원 / 10만원
    assert selection.tick_rate(21_000) == pytest.approx(50 / 21_000)   # 0.24%
    assert selection.tick_rate(35_000, "ETF") == pytest.approx(5 / 35_000)
    ok = selection.check(market="KR", name="삼성전자", price=100_000)
    assert ok == {"checked": True, "tick_rate": pytest.approx(0.001), "notes": []}
    coarse = selection.check(market="KR", name="x", price=21_000)
    assert len(coarse["notes"]) == 1 and "0.24%" in coarse["notes"][0]
    # 같은 가격이라도 ETF 는 한 칸이 5원이라 걸리지 않는다
    assert selection.check(market="KR", name="x", price=21_000, security_type="ETF")["notes"] == []


def test_leveraged_and_inverse_products_are_flagged_by_name():
    for name in ("KODEX 레버리지", "KODEX 200선물인버스2X", "TIGER 인버스"):
        assert selection.is_leveraged(name)
    for name in ("KODEX 200", "삼성전자", "", None):
        assert not selection.is_leveraged(name)
    res = selection.check(market="KR", name="KODEX 레버리지", price=None)
    assert res["checked"] is False and "레버리지" in res["notes"][0]


def test_thin_trading_is_flagged_only_when_bars_are_known():
    base = {"market": "KR", "name": "x", "price": 100_000, "order_amount": 300_000}
    assert selection.check(**base, minute_value=None)["notes"] == []          # 모르면 말하지 않는다
    assert selection.check(**base, minute_value=5_000_000)["notes"] == []
    thin = selection.check(**base, minute_value=2_000_000)
    assert len(thin["notes"]) == 1 and "거래되는 금액" in thin["notes"][0]
    # 미국 종목은 호가 단위가 달라 점검하지 않는다
    assert selection.check(market="US", name="AAPL", price=200.0)["checked"] is False


def test_watchlist_is_checked_from_stored_bars(tmp_path):
    init_db(tmp_path / "t.sqlite")
    conn = connect(tmp_path / "t.sqlite")
    sid = repo.ensure_symbol(conn, "KR", "000001", "가", "STOCK")
    repo.upsert_candles(conn, sid, "1m", to_api_candles(day_with_outcome(date(2026, 3, 25), "win")))
    conn.commit()
    symbols = [{"market": "KR", "code": "000001", "name": "가"},
               {"market": "KR", "code": "000002", "name": "나"}]
    first, second = selection.check_symbols(conn, symbols, 300_000)
    assert first["checked"] and first["tick_rate"] == pytest.approx(100 / selection.last_price(
        conn, sid))
    assert second == {"checked": False, "tick_rate": None, "notes": []}       # 기록이 없는 종목
    # 방금 본 가격이 있으면 그것을 먼저 쓴다
    live = selection.check_symbols(conn, symbols, 300_000, {"KR:000002": 3_000.0})[1]
    assert live["checked"] and "0.17%" in live["notes"][0]
    conn.close()
