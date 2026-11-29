"""그림자 추적: 사지 않은 신호와 다른 목표·손절 조합을 가상으로 따라가 기록한다."""
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from helpers import KST, to_api_candles

from puddle_trader.api.client import TossApiError, TossClient
from puddle_trader.api.endpoints import MarketData, StockInfo
from puddle_trader.backtest import engine
from puddle_trader.backtest.engine import ExitParams, LimitParams, SessionParams
from puddle_trader.bars import Bar
from puddle_trader.config import AppConfig, Credentials
from puddle_trader.costs import CostModel
from puddle_trader.db import init_db
from puddle_trader.db.database import connect
from puddle_trader.devtools import bench
from puddle_trader.devtools.fake_server import BASE_PRICE, FakeTossServer
from puddle_trader.realtime.scanner import Scanner, SymbolSpec
from puddle_trader.strategy.detector import DetectorParams, Signal
from puddle_trader.ui import service

BOUNDARY = datetime(2026, 3, 25, 11, 0, tzinfo=KST)   # 수요일 장중
CODES = ["000001", "000002", "000003"]
VARIANTS = [(0.009, -0.005), (0.012, -0.006)]
REPO_CONFIG = Path(__file__).resolve().parents[1] / "config"


def _cfg() -> AppConfig:
    load = lambda name: yaml.safe_load((REPO_CONFIG / name).read_text(encoding="utf-8"))  # noqa: E731
    return AppConfig(strategy=load("strategy.yaml"), risk=load("risk.yaml"))


@pytest.fixture
def env(tmp_path):
    clock = bench.VirtualClock()
    server = FakeTossServer(latency_ms=0, signal_symbols={CODES[0]}, now_fn=clock.now).start()
    cfg = AppConfig(api={"base_url": server.base_url, "token_cache_path": "",
                         "retry_backoff_seconds": 0})
    client = TossClient(Credentials("cid", "secret", 1), cfg)
    init_db(tmp_path / "t.sqlite")
    conn = connect(tmp_path / "t.sqlite")
    yield clock, server, client, conn
    client.close()
    server.stop()


def _scanner(client, conn, clock, limits=None, **kw) -> Scanner:
    specs = [SymbolSpec("KR", c, c, "STOCK") for c in CODES]
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("shadow_variants", VARIANTS)
    kw.setdefault("shadow_hash", "rules-a")
    return Scanner(MarketData(client), specs, DetectorParams(), ExitParams(), SessionParams(),
                   limits or LimitParams(), conn=conn, now_fn=clock.now, **kw)


def _enter(sc, clock, boundary=BOUNDARY, signal=CODES[0]):
    for spec in sc.symbols:
        sc.tape.add(spec.id, boundary - sc.tape.window - timedelta(seconds=5), BASE_PRICE)
        if spec.code == signal:
            sc.tape.add(spec.id, boundary - timedelta(minutes=3), 98_500.0)
            sc.tape.add(spec.id, boundary - timedelta(seconds=2), 99_300.0)
        else:
            sc.tape.add(spec.id, boundary - timedelta(seconds=2), BASE_PRICE)
    clock.set(boundary + timedelta(seconds=1))
    return sc.on_minute_close(boundary)


def _shadows(conn):
    return conn.execute("select reason, tp_rate, sl_rate, entry_price, tp_price, sl_price, "
                        "exit_time, result, pnl_rate, config_hash from shadow_trades "
                        "order by id").fetchall()


# ---- 기록 ---------------------------------------------------------------------
def test_a_signal_that_is_not_bought_is_still_recorded_and_followed(env):
    clock, server, client, conn = env
    sc = _scanner(client, conn, clock, LimitParams(max_daily_entries=0))    # 오늘은 더 못 산다
    assert _enter(sc, clock) == []
    assert conn.execute("select count(*) from paper_trades").fetchone()[0] == 0
    sig = conn.execute("select decision, reason, entry_price from signals").fetchone()
    assert (sig["decision"], sig["reason"]) == ("SKIP", "daily_cap")
    rows = _shadows(conn)
    assert [(r["reason"], r["tp_rate"], r["sl_rate"]) for r in rows] == [
        ("daily_cap", 0.009, -0.005), ("daily_cap", 0.012, -0.006)]
    # 호가를 조회하지 않았으므로, 방금 본 가격(99,300)에서 한 칸 비싸게 산 것으로 본다
    assert all(r["entry_price"] == 99_400 and r["config_hash"] == "rules-a" for r in rows)
    assert (rows[0]["tp_price"], rows[0]["sl_price"]) == (100_300, 98_900)
    assert (rows[1]["tp_price"], rows[1]["sl_price"]) == (100_600, 98_800)
    assert "/api/v1/orderbook" not in server.calls          # 사지 않을 것이라 호가는 안 본다
    # 같은 종목은 하나만 따라간다
    assert _enter(sc, clock, BOUNDARY + timedelta(minutes=1)) == []
    assert len(_shadows(conn)) == 2 and sc.stats.counter("shadow_signals") == 1
    sc.close()


def test_a_bought_signal_is_followed_with_every_variant_too(env):
    clock, _server, client, conn = env
    sc = _scanner(client, conn, clock)
    assert len(_enter(sc, clock)) == 1
    rows = _shadows(conn)
    assert [r["reason"] for r in rows] == ["entered", "entered"]
    assert all(r["entry_price"] == 99_300 for r in rows)                  # 실제 연습 매수가
    assert conn.execute("select decision from signals").fetchone()[0] == "PAPER_ENTRY"
    sc.close()


def test_reasons_tell_limits_apart_from_rule_filters(env):
    clock, server, client, conn = env
    server.warnings[CODES[0]] = [{"warningType": "VI_STATIC"}]
    sc = _scanner(client, conn, clock, warnings_fn=StockInfo(client).warnings)
    assert _enter(sc, clock) == []
    assert {r["reason"] for r in _shadows(conn)} == {"warning"}
    sc.close()
    conn.execute("delete from shadow_trades")
    conn.execute("delete from signals")
    sc = _scanner(client, conn, clock)
    sid = sc.symbols[0].id
    sc.poll(clock.now())                                   # 오늘 상태를 만든다
    sc._state.blocked_until[sid] = BOUNDARY + timedelta(minutes=30)     # 손절 뒤 쉬는 중
    assert _enter(sc, clock) == []
    assert {r["reason"] for r in _shadows(conn)} == {"cooldown"}
    sc.close()


def test_nothing_changes_when_shadow_tracking_is_off(env):
    clock, server, client, conn = env
    sc = _scanner(client, conn, clock, LimitParams(max_daily_entries=0), shadow_variants=None)
    assert _enter(sc, clock) == []
    assert "/api/v1/candles" not in server.calls           # 못 사는 날에는 분봉도 조회하지 않는다
    assert _shadows(conn) == [] and conn.execute("select count(*) from signals").fetchone()[0] == 0
    sc.close()


# ---- 결과 계산 -----------------------------------------------------------------
class StubMD:
    client = None

    def __init__(self, bars, fail=0):
        self.bars, self.fail = bars, fail

    def candles(self, code, interval="1m", count=100, before=None):
        if self.fail:
            self.fail -= 1
            raise TossApiError(500, "internal-error", "x")
        return {"candles": to_api_candles(self.bars), "nextBefore": None}


def _bar(hhmm, o, h, lo, c) -> Bar:
    hour, minute = map(int, hhmm.split(":"))
    return Bar(datetime(2026, 3, 25, hour, minute, tzinfo=KST), float(o), float(h), float(lo),
               float(c), 100.0)


@pytest.fixture
def conn(tmp_path):
    init_db(tmp_path / "t.sqlite")
    c = connect(tmp_path / "t.sqlite")
    yield c
    c.close()


def _start(conn, bars, fail=0, hash_="rules-a", reason="daily_cap", code=CODES[0]):
    """11:00 에 신호가 나 99,300 에 산 것으로 따라가기 시작한 스캐너."""
    now = [BOUNDARY + timedelta(seconds=1)]
    sc = Scanner(StubMD(bars, fail), [SymbolSpec("KR", c, c, "STOCK") for c in CODES],
                 DetectorParams(), ExitParams(), SessionParams(), LimitParams(), conn=conn,
                 now_fn=lambda: now[0], shadow_variants=VARIANTS, shadow_hash=hash_)
    spec = next(s for s in sc.symbols if s.code == code)
    sig = Signal(index=0, score=80.0, conditions={}, features={})
    sc._shadow(spec, sig, BOUNDARY, reason, 99_300.0)
    conn.commit()
    return sc, now


def test_results_are_computed_from_minute_bars_after_the_holding_time(conn):
    # 진입한 봉에서 100,200(첫 조합의 목표가)을 찍고, 뒤에 98,700(둘째 조합의 손절가)까지 내린다
    bars = [_bar("10:59", 99000, 99300, 99000, 99300), _bar("11:00", 99300, 100250, 99250, 100100),
            _bar("11:01", 100100, 100150, 99500, 99600), _bar("11:02", 99600, 99600, 98650, 98700)]
    sc, now = _start(conn, bars)
    now[0] = BOUNDARY + timedelta(minutes=10)
    assert sc.resolve_shadows() == 0                        # 아직 보유 시간 안이다
    now[0] = BOUNDARY + timedelta(minutes=17)
    assert sc.resolve_shadows() == 1 and sc._shadow_open == {}
    first, second = _shadows(conn)
    assert (first["result"], first["exit_time"][11:16]) == ("WIN", "11:01")
    assert first["pnl_rate"] > 0.006                        # +0.9% 에서 비용을 뺀 값
    assert (second["result"], second["exit_time"][11:16]) == ("LOSS", "11:03")
    assert second["pnl_rate"] < -0.006
    assert sc.resolve_shadows() == 0                        # 한 번만 확정한다
    sc.close()


def test_a_quiet_trade_ends_at_the_holding_time(conn):
    bars = [_bar(f"11:{m:02d}", 99300, 99350, 99250, 99300) for m in range(0, 30)]
    sc, now = _start(conn, bars)
    now[0] = BOUNDARY + timedelta(minutes=17)
    sc.resolve_shadows()
    assert {r["result"] for r in _shadows(conn)} == {"TIMEOUT"}
    assert {r["exit_time"][11:16] for r in _shadows(conn)} == {"11:15"}
    sc.close()


def test_missing_bars_and_repeated_api_errors_end_as_unknown(conn):
    sc, now = _start(conn, [_bar("11:30", 99000, 99000, 99000, 99000)])   # 진입 시각까지 못 닿는다
    now[0] = BOUNDARY + timedelta(minutes=17)
    assert sc.resolve_shadows() == 1
    assert {r["result"] for r in _shadows(conn)} == {"INVALID"}
    sc.close()
    conn.execute("delete from shadow_trades")
    sc, now = _start(conn, [], fail=99)
    now[0] = BOUNDARY + timedelta(minutes=17)
    for _ in range(4):
        assert sc.resolve_shadows() == 0                    # 조회 실패: 다음 분에 다시 시도한다
    assert sc.resolve_shadows() == 1 and sc.stats.counter("shadow_errors") == 5
    assert {r["result"] for r in _shadows(conn)} == {"INVALID"}
    sc.close()


def test_open_shadows_are_picked_up_again_after_a_restart(conn):
    bars = [_bar("11:00", 99300, 100250, 99250, 100100),
            _bar("11:01", 100100, 100700, 100000, 100600)]
    first, _now = _start(conn, bars)
    first.close()
    now = BOUNDARY + timedelta(minutes=20)
    again = Scanner(StubMD(bars), [SymbolSpec("KR", c, c, "STOCK") for c in CODES[1:]],
                    DetectorParams(), ExitParams(), SessionParams(), LimitParams(), conn=conn,
                    now_fn=lambda: now, shadow_variants=VARIANTS, shadow_hash="rules-a")
    again.recover_open_trades(now)                          # 지금은 지켜보지 않는 종목이어도 읽는다
    assert len(again._shadow_open["KR:000001"].variants) == 2
    assert again.resolve_shadows() == 1
    assert [r["result"] for r in _shadows(conn)] == ["WIN", "WIN"]
    again.close()


# ---- 요약 ---------------------------------------------------------------------
def test_summary_counts_only_would_be_entries_under_the_current_rules(conn):
    cfg = _cfg()
    current = engine.detect_fingerprint(cfg.strategy)
    assert engine.shadow_variants(cfg.strategy) == [(0.009, -0.005), (0.012, -0.006),
                                                    (0.015, -0.007)]
    assert engine.shadow_variants({"shadow": {"enabled": False}}) == []
    win = [_bar("11:00", 99300, 100250, 99250, 100100),
           _bar("11:01", 100100, 100700, 100000, 100600)]
    loss = [_bar("11:00", 99300, 99350, 98600, 98700)]
    for bars, code, reason, hash_ in ((win, CODES[0], "daily_cap", current),
                                      (loss, CODES[1], "cooldown", current),
                                      (loss, CODES[2], "warning", current)):   # 규칙이 거른 신호
        sc, now = _start(conn, bars, hash_=hash_, reason=reason, code=code)
        now[0] = BOUNDARY + timedelta(minutes=17)
        sc.resolve_shadows()
        sc.close()
    stats = service.shadow_stats(conn, cfg)
    assert stats["enabled"] and (stats["signals"], stats["filtered"], stats["days"]) == (2, 1, 1)
    first = stats["variants"][0]
    assert first["current"] and (first["tp_rate"], first["sl_rate"]) == (0.009, -0.005)
    assert (first["n"], first["wins"]) == (2, 1)
    cost = CostModel.from_config(cfg.strategy["costs"], "STOCK")
    # 하나는 목표가(100,200)에, 하나는 손절가에서 한 칸 아래(98,700)에 팔렸다
    nets = [cost.net_rate(99_300, 100_200), cost.net_rate(99_300, 98_700)]
    assert first["avg_net"] == round(sum(nets) / 2 * 300_000) and first["avg_net"] < 0
    # 신호를 고르는 규칙이 바뀌면(지문이 다르면) 그 전 기록은 세지 않는다
    conn.execute("update shadow_trades set config_hash = 'old-rules'")
    assert service.shadow_stats(conn, cfg)["signals"] == 0
    # 목표·손절이나 하루 횟수를 바꾸는 것은 '신호를 고르는 규칙'이 아니다
    other = dict(cfg.strategy, exit=dict(cfg.strategy["exit"], stop_loss_rate=-0.007))
    assert engine.detect_fingerprint(other) == current
    stricter = dict(cfg.strategy, puddle=dict(cfg.strategy["puddle"], min_drop_rate=-0.02))
    assert engine.detect_fingerprint(stricter) != current
