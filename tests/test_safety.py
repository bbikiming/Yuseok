"""안전장치: 하루 한도, 재시작 복구, 시장 상태 가드 (docs/IMPROVEMENT_PLAN.md A2~A4)."""
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from helpers import KST, to_api_candles

from puddle_trader import risk
from puddle_trader.api.client import TossApiError, TossClient
from puddle_trader.api.endpoints import MarketData, MarketInfo, StockInfo
from puddle_trader.backtest import engine
from puddle_trader.backtest.engine import ExitParams, LimitParams, SessionParams
from puddle_trader.bars import Bar
from puddle_trader.config import AppConfig, Credentials, _load_yaml
from puddle_trader.costs import CostModel
from puddle_trader.db import init_db
from puddle_trader.db.database import connect
from puddle_trader.devtools import bench
from puddle_trader.devtools.fake_server import BASE_PRICE, FakeTossServer
from puddle_trader.realtime.scanner import Position, Scanner, SymbolSpec, load_day_state
from puddle_trader.risk import DayGuard, GuardParams
from puddle_trader.strategy.detector import DetectorParams

BOUNDARY = datetime(2026, 3, 25, 11, 0, tzinfo=KST)   # 수요일 장중
CODES = ["000001", "000002", "000003"]
REPO_CONFIG = Path(__file__).resolve().parents[1] / "config"
NO_REST = {"max_symbol_entries_per_day": 9, "max_daily_entries": 9, "after_loss_minutes": 0,
           "after_trade_minutes": 0}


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


def _scanner(client, conn, clock, limits: LimitParams | None = None, **kw) -> Scanner:
    specs = [SymbolSpec("KR", c, c, "STOCK") for c in CODES]
    kw.setdefault("sleep", lambda s: None)
    return Scanner(MarketData(client), specs, DetectorParams(), ExitParams(), SessionParams(),
                   limits or LimitParams(), conn=conn, now_fn=clock.now, **kw)


def _seed_tape(sc: Scanner, boundary=BOUNDARY, signal=CODES[0]):
    for spec in sc.symbols:
        sc.tape.add(spec.id, boundary - sc.tape.window - timedelta(seconds=5), BASE_PRICE)
        if spec.code == signal:
            sc.tape.add(spec.id, boundary - timedelta(minutes=3), 98_500.0)
            sc.tape.add(spec.id, boundary - timedelta(seconds=2), 99_300.0)
        else:
            sc.tape.add(spec.id, boundary - timedelta(seconds=2), BASE_PRICE)


def _enter(sc: Scanner, clock, boundary=BOUNDARY, signal=CODES[0]) -> list[Position]:
    _seed_tape(sc, boundary, signal)
    clock.set(boundary + timedelta(seconds=1))
    return sc.on_minute_close(boundary)


def _lose(sc: Scanner, clock, server, boundary=BOUNDARY, signal=CODES[0]) -> None:
    """신호 한 번에 연습으로 사고, 가격을 내려 손절로 끝낸다."""
    assert len(_enter(sc, clock, boundary, signal)) == 1
    server.price_override[signal] = 98_700.0
    assert [t.result for t in sc.poll(clock.now())] == ["LOSS"]
    server.price_override.clear()


# ---- 하루 한도 (risk.DayGuard) ---------------------------------------------------
def test_guard_is_off_by_default_and_reads_limits_from_config():
    assert DayGuard().limit is None and GuardParams().daily_loss_rate(-0.005) is None
    guard = GuardParams.from_config(_load_yaml_from_repo("risk.yaml"),
                                    _load_yaml_from_repo("strategy.yaml"))
    # 손절 한 번의 손실(0.5% + 수수료 0.03% + 거래세 0.20%)의 3배와, 10만원 / 30만원 중 작은 쪽
    assert guard.daily_loss_rate(-0.005) == pytest.approx(3 * 0.0073)
    assert guard.daily_loss_rate(-0.20) == pytest.approx(100_000 / 300_000)
    assert guard.max_consecutive_losses == 3 and guard.api_error_limit == 5


def _load_yaml_from_repo(name: str) -> dict:
    import yaml

    return yaml.safe_load((REPO_CONFIG / name).read_text(encoding="utf-8"))


def test_guard_halts_on_daily_loss_and_stays_halted():
    g = DayGuard(GuardParams(loss_multiple=2, cost_rate=0.002), stop_loss_rate=-0.005)
    assert g.limit == pytest.approx(0.014)
    g.record(-0.008)
    assert g.halted() is None and g.usage()["loss_used"] == pytest.approx(0.008 / 0.014)
    g.record(+0.004)                      # 이익은 손실을 상쇄한다
    g.record(-0.011)
    assert g.halted() == risk.DAILY_LOSS and g.usage()["loss_used"] == 1.0
    g.record(+0.05)                       # 뒤늦게 이익이 나도 그날은 풀리지 않는다
    assert g.halted() == risk.DAILY_LOSS


def test_guard_halts_on_consecutive_losses():
    g = DayGuard(GuardParams(max_consecutive_losses=3))
    for net in (-0.001, -0.001, +0.002, -0.001, -0.001):
        g.record(net)
    assert g.halted() is None and g.streak == 2      # 이익이 끼면 다시 센다
    g.record(0.0)                                     # 비용을 빼고 0 이하면 잃은 것으로 센다
    assert g.halted() == risk.CONSECUTIVE_LOSSES


# ---- 백테스트가 같은 한도를 쓴다 ----------------------------------------------------
def _trade(day: str, entry: str, exit_: str, net: float) -> engine.Trade:
    return engine.Trade(symbol_id="KR:1", signal_time=f"{day}T{entry}:00+09:00",
                        entry_time=f"{day}T{entry}:00+09:00", entry_price=100.0,
                        exit_time=f"{day}T{exit_}:00+09:00", exit_price=100.0, result="LOSS",
                        gross_rate=net, net_rate=net, puddle_score=80.0, features={})


def test_backtest_stops_entering_after_the_limit_is_hit():
    limits = LimitParams(max_daily_entries=9, guard=GuardParams(max_consecutive_losses=2))
    trades = [
        _trade("2026-03-25", "10:00", "10:05", -0.01),
        _trade("2026-03-25", "10:03", "10:10", -0.01),   # 첫 거래가 끝나기 전에 들어갔다
        _trade("2026-03-25", "10:07", "10:20", +0.02),   # 이때까지 끝난 손실은 1건뿐
        _trade("2026-03-25", "10:12", "10:15", -0.01),   # 10:11 에 두 번째 손실 확정 → 못 들어감
        _trade("2026-03-26", "10:00", "10:05", -0.01),   # 다음 날은 새로 센다
    ]
    kept = engine.apply_day_limits(list(reversed(trades)), limits)
    assert [t.entry_time[5:16] for t in kept] == ["03-25T10:00", "03-25T10:03", "03-25T10:07",
                                                  "03-26T10:00"]
    # 끝난 봉이 닫힌 직후(10:06)의 진입은 그 결과를 안다
    known = [_trade("2026-03-25", "10:00", "10:05", -0.01),
             _trade("2026-03-25", "10:06", "10:08", -0.01)]
    one = LimitParams(max_daily_entries=9, guard=GuardParams(max_consecutive_losses=1))
    assert len(engine.apply_day_limits(known, one)) == 1
    # 한도가 꺼져 있으면(기본값) 진입 횟수 제한만 적용된다
    assert len(engine.apply_day_limits(trades, LimitParams(max_daily_entries=9))) == 5
    assert len(engine.apply_daily_cap(trades, 2)) == 3


def test_realtime_and_backtest_halt_at_the_same_trade():
    """같은 거래 순서를 주면 두 엔진이 같은 지점에서 멈춘다 (같은 DayGuard 를 쓰므로)."""
    params = GuardParams(loss_multiple=2, cost_rate=0.0023, max_consecutive_losses=3)
    nets = [-0.0075, +0.0065, -0.0075, -0.0079, -0.0075, +0.0065, -0.0075]
    trades = [_trade("2026-03-25", f"10:{10 * i:02d}", f"10:{10 * i + 5:02d}", n)
              for i, n in enumerate(nets[:6])] + [_trade("2026-03-25", "11:00", "11:05", nets[6])]
    kept = engine.apply_day_limits(trades, LimitParams(max_daily_entries=99, guard=params), -0.005)
    live = DayGuard(params, -0.005)
    entered = 0
    for net in nets:                      # 실시간: 진입 전에 묻고, 끝나면 기록한다
        if live.halted():
            break
        entered += 1
        live.record(net)
    assert len(kept) == entered == 4 and live.halted() == risk.DAILY_LOSS


# ---- 실시간 감시가 한도를 지킨다 ---------------------------------------------------
def test_scanner_stops_buying_after_consecutive_losses(env):
    clock, server, client, conn = env
    limits = LimitParams(**NO_REST, guard=GuardParams(max_consecutive_losses=1))
    sc = _scanner(client, conn, clock, limits)
    _lose(sc, clock, server)
    assert sc.entry_block(clock.now()) == risk.CONSECUTIVE_LOSSES
    later = BOUNDARY + timedelta(minutes=5)
    assert _enter(sc, clock, later) == [] and sc.stats.counter("skipped_halted") == 1
    assert sc.expected_candidates(later) == 0          # 사전 연결도 하지 않는다
    assert sc.guard_status(clock.now())["halted"] == risk.CONSECUTIVE_LOSSES
    sc.close()
    # 한도가 없으면 같은 상황에서 다시 산다 (멈춘 이유가 한도임을 확인)
    conn.execute("delete from paper_trades")
    conn.execute("delete from signals")
    free = _scanner(client, conn, clock, LimitParams(**NO_REST))
    _lose(free, clock, server)
    assert len(_enter(free, clock, later)) == 1
    free.close()


def test_scanner_stops_buying_at_the_daily_loss_limit_but_keeps_selling(env):
    clock, server, client, conn = env
    # 손절 한 번(-0.5% 남짓)이면 한도(0.5%)에 닿는다
    limits = LimitParams(**NO_REST, guard=GuardParams(loss_multiple=1))
    sc = _scanner(client, conn, clock, limits)
    assert len(_enter(sc, clock)) == 1
    spec = sc.symbols[1]
    cost = CostModel.from_config(None, "STOCK")
    held = Position(spec=spec, signal_id="held", entry_time=clock.now(), entry_price=BASE_PRICE,
                    tp=101_000.0, sl=99_500.0, deadline=clock.now() + timedelta(minutes=15),
                    cost=cost)
    sc.positions[spec.id] = held                       # 한도에 닿을 때 들고 있던 것
    server.price_override[CODES[0]] = 98_700.0
    assert [t.result for t in sc.poll(clock.now())] == ["LOSS"]
    assert sc.entry_block(clock.now()) == risk.DAILY_LOSS
    assert _enter(sc, clock, BOUNDARY + timedelta(minutes=5), CODES[2]) == []
    server.price_override[spec.code] = 101_500.0       # 들고 있던 것은 규칙대로 판다
    assert [t.result for t in sc.poll(clock.now())] == ["WIN"]
    assert sc.entry_block(clock.now()) == risk.DAILY_LOSS   # 이익으로 끝나도 풀리지 않는다
    sc.close()


def test_repeated_api_errors_pause_new_entries_for_a_while(env):
    clock, _server, client, conn = env
    limits = LimitParams(guard=GuardParams(api_error_limit=3, api_error_pause_minutes=10))
    sc = _scanner(client, conn, clock, limits)
    clock.set(BOUNDARY)
    for ok in (False, False, True, False, False):      # 중간에 한 번 성공하면 다시 센다
        sc._note_api(ok, clock.now())
    assert sc.entry_block(clock.now()) is None
    sc._note_api(False, clock.now())
    assert sc.entry_block(clock.now()) == risk.API_ERRORS
    assert sc.guard_status(clock.now())["halted"] == risk.API_ERRORS
    assert _enter(sc, clock, BOUNDARY + timedelta(minutes=5)) == []
    assert sc.entry_block(BOUNDARY + timedelta(minutes=11)) is None    # 10분 뒤 다시 산다
    sc.close()


def test_run_loop_reports_the_halt_and_counts_failed_polls(env):
    import threading

    clock, server, client, _conn = env
    limits = LimitParams(guard=GuardParams(api_error_limit=2, api_error_pause_minutes=10))
    sc = _scanner(client, None, clock, limits)       # 루프가 다른 스레드에서 돈다: DB 없이
    clock.set(BOUNDARY + timedelta(seconds=30))
    server.fail_paths = {"/api/v1/prices"}
    events, stop = [], threading.Event()

    def on_event(kind, obj):
        events.append((kind, obj if isinstance(obj, str) else None))
        if kind == "halt":
            stop.set()

    thread = threading.Thread(target=sc.run, args=(stop, 0.01, on_event), daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert ("halt", risk.API_ERRORS) in events and sc.stats.counter("loop_errors") >= 2
    sc.close()


# ---- 껐다 켜도 한도가 이어진다 -----------------------------------------------------
def test_day_state_survives_a_restart(env):
    clock, server, client, conn = env
    limits = LimitParams(max_symbol_entries_per_day=2, max_daily_entries=5,
                         after_loss_minutes=30, after_trade_minutes=10,
                         guard=GuardParams(max_consecutive_losses=1))
    first = _scanner(client, conn, clock, limits)
    _lose(first, clock, server)
    lost_at = datetime.fromisoformat(
        conn.execute("select exit_time from paper_trades").fetchone()[0])
    first.close()

    again = _scanner(client, conn, clock, limits)       # 프로그램을 다시 켠 것과 같다
    again.poll(clock.now())
    state = again._state
    sid = again.symbols[0].id
    assert state.entries == 1 and state.per_symbol == {sid: 1}
    assert state.blocked_until[sid] == lost_at + timedelta(minutes=30)
    assert again.entry_block(clock.now()) == risk.CONSECUTIVE_LOSSES
    assert _enter(again, clock, BOUNDARY + timedelta(minutes=40)) == []
    again.close()
    # 다음 날은 새로 시작한다
    tomorrow = load_day_state(conn, (BOUNDARY + timedelta(days=1)).date(), limits, -0.005)
    assert tomorrow.entries == 0 and tomorrow.guard.halted() is None


# ---- 꺼져 있던 사이의 연습 매매 ----------------------------------------------------
class StubMD:
    """정해 둔 1분봉만 돌려주는 가짜 시세."""

    client = None

    def __init__(self, bars: list[Bar], error: bool = False):
        self.bars, self.error, self.calls = bars, error, 0

    def candles(self, code, interval="1m", count=100, before=None):
        self.calls += 1
        if self.error:
            raise TossApiError(500, "internal-error", "x")
        return {"candles": to_api_candles(self.bars), "nextBefore": None}


ENTRY = datetime(2026, 3, 25, 10, 21, 0, 200_000, tzinfo=KST)


def _bar(hhmm: str, o, h, lo, c) -> Bar:
    hour, minute = map(int, hhmm.split(":"))
    return Bar(datetime(2026, 3, 25, hour, minute, tzinfo=KST), float(o), float(h), float(lo),
               float(c), 100.0)


def _open_trade(conn, code=CODES[0]) -> None:
    conn.execute("INSERT OR IGNORE INTO symbols(id, market, code, name, security_type) "
                 "VALUES (?, 'KR', ?, ?, 'STOCK')", (f"KR:{code}", code, code))
    conn.execute("INSERT INTO signals(id, symbol_id, detected_at, strategy, entry_price, "
                 "rule_passed, decision) VALUES ('sig', ?, ?, 'puddle_rebound', 99300, 1, "
                 "'PAPER_ENTRY')", (f"KR:{code}", ENTRY.replace(microsecond=0).isoformat()))
    conn.execute("INSERT INTO paper_trades(id, signal_id, entry_time, entry_price, tp2_price, "
                 "sl_price, qty) VALUES ('pt', 'sig', ?, 99300, 100200, 98800, 3)",
                 (ENTRY.isoformat(),))
    conn.commit()


def _recover(conn, bars, now, error=False, codes=CODES):
    md = StubMD(bars, error)
    specs = [SymbolSpec("KR", c, c, "STOCK") for c in codes]
    sc = Scanner(md, specs, DetectorParams(), ExitParams(), SessionParams(), LimitParams(),
                 conn=conn, now_fn=lambda: now)
    out = sc.recover_open_trades(now)
    row = conn.execute(
        "select exit_time, exit_price, result, pnl_rate from paper_trades").fetchone()
    return sc, out, row


@pytest.fixture
def conn(tmp_path):
    init_db(tmp_path / "t.sqlite")
    c = connect(tmp_path / "t.sqlite")
    yield c
    c.close()


def test_recovery_replays_the_missed_minutes_against_the_trade(conn):
    _open_trade(conn)
    later = ENTRY + timedelta(hours=1)
    # 진입한 봉의 고가(100,300)는 목표가 도달로 치지 않는다. 다음 봉에서 손절가가 깨졌다.
    bars = [_bar("10:20", 99000, 99300, 99000, 99300), _bar("10:21", 99300, 100300, 99200, 99400),
            _bar("10:22", 99400, 99400, 98700, 98750), _bar("10:23", 98750, 100500, 98750, 100400)]
    sc, out, row = _recover(conn, bars, later)
    assert out == {"closed": 1, "resumed": 0, "invalid": 0, "pending": 0}
    assert row["result"] == "LOSS" and row["exit_price"] == 98_700     # 손절가에서 한 칸 아래
    assert row["exit_time"] == datetime(2026, 3, 25, 10, 23, tzinfo=KST).isoformat()
    assert row["pnl_rate"] < -0.005 and sc.positions == {}
    sc.close()


def test_recovery_prefers_the_stop_when_both_prices_are_touched(conn):
    _open_trade(conn)
    bars = [_bar("10:21", 99300, 99400, 99200, 99400), _bar("10:22", 99400, 100300, 98800, 99500)]
    sc, _out, row = _recover(conn, bars, ENTRY + timedelta(hours=1))
    assert row["result"] == "LOSS"
    sc.close()


def test_recovery_records_a_win_and_a_time_exit(conn):
    _open_trade(conn)
    win = [_bar("10:21", 99300, 99400, 99200, 99400), _bar("10:22", 99400, 100300, 99400, 100200)]
    sc, _out, row = _recover(conn, win, ENTRY + timedelta(hours=1))
    assert (row["result"], row["exit_price"]) == ("WIN", 100_200)
    sc.close()
    conn.execute("update paper_trades set exit_time=null, exit_price=null, result=null")
    flat = [_bar(f"10:{m}", 99300, 99350, 99250, 99300) for m in range(21, 50)]
    sc, _out, row = _recover(conn, flat, ENTRY + timedelta(hours=1))
    assert row["result"] == "TIMEOUT" and row["exit_price"] == 99_200   # 종가에서 한 칸 아래
    assert row["exit_time"] == (ENTRY + timedelta(minutes=15)).isoformat()
    sc.close()


def test_recovery_marks_the_trade_unknown_when_the_minutes_cannot_be_fetched(conn, tmp_path):
    from puddle_trader.ui import service

    _open_trade(conn)
    only_later = [_bar("11:00", 99000, 99000, 99000, 99000)]     # 진입 시각까지 닿지 못한다
    sc, out, row = _recover(conn, only_later, ENTRY + timedelta(days=3))
    assert out["invalid"] == 1 and row["result"] == "INVALID"
    assert row["exit_price"] is None and row["pnl_rate"] is None
    sc.close()
    # 지워 없애지 않고 건수로 남긴다. 합계와 판정에는 넣지 않는다.
    cfg = AppConfig(strategy=_load_yaml_from_repo("strategy.yaml"),
                    risk=_load_yaml_from_repo("risk.yaml"))
    hist = service.history(conn, cfg)
    assert hist["summary"]["invalid"] == 1 and hist["summary"]["closed"] == 0
    assert hist["trades"][0]["result_text"] == "결과를 확인하지 못했어요"
    stats = service.paper_stats(conn, cfg)
    assert stats["invalid"] == 1 and stats["n"] == 0
    assert load_day_state(conn, ENTRY.date(), LimitParams(), -0.005).entries == 1


def test_recovery_keeps_watching_a_trade_that_is_still_inside_its_holding_time(conn):
    _open_trade(conn)
    bars = [_bar("10:20", 99000, 99300, 99000, 99300), _bar("10:21", 99300, 99400, 99200, 99400),
            _bar("10:22", 99400, 99500, 99300, 99400)]
    sc, out, row = _recover(conn, bars, ENTRY + timedelta(minutes=3))
    assert out["resumed"] == 1 and row["exit_time"] is None
    pos = sc.positions["KR:000001"]
    assert (pos.tp, pos.sl, pos.qty) == (100_200, 98_800, 3)
    assert pos.deadline == ENTRY + timedelta(minutes=15)
    sc.close()
    # 지금은 지켜보지 않는 종목이면 이어서 볼 수 없다: 시간이 지난 뒤 다시 켤 때 확정한다
    sc, out, row = _recover(conn, bars, ENTRY + timedelta(minutes=3), codes=CODES[1:])
    assert out["pending"] == 1 and row["exit_time"] is None and sc.positions == {}
    sc.close()


def test_recovery_leaves_the_trade_open_when_the_api_fails(conn):
    _open_trade(conn)
    sc, out, row = _recover(conn, [], ENTRY + timedelta(hours=1), error=True)
    assert out["pending"] == 1 and row["exit_time"] is None
    assert sc.stats.counter("recover_errors") == 1
    sc.close()


# ---- 시장 상태 가드 ----------------------------------------------------------------
def test_symbols_with_a_buying_caution_are_not_bought(env):
    clock, server, client, conn = env
    server.warnings[CODES[0]] = [{"warningType": "VI_DYNAMIC", "exchange": "KRX",
                                  "startDate": "2026-03-25", "endDate": None}]
    sc = _scanner(client, conn, clock, warnings_fn=StockInfo(client).warnings)
    assert _enter(sc, clock) == [] and sc.stats.counter("skipped_warning") == 1
    server.warnings.clear()
    assert len(_enter(sc, clock, BOUNDARY + timedelta(minutes=1))) == 1
    assert server.calls[f"/api/v1/stocks/{CODES[0]}/warnings"] == 2
    sc.close()


def test_no_entry_when_the_caution_check_fails(env):
    clock, server, client, conn = env
    server.fail_paths = {f"/api/v1/stocks/{CODES[0]}/warnings"}
    sc = _scanner(client, conn, clock, warnings_fn=StockInfo(client).warnings)
    assert _enter(sc, clock) == [] and sc.stats.counter("warning_errors") == 1
    assert sc.stats.counter("skipped_warning") == 1
    sc.close()


def test_no_entry_while_the_market_proxy_is_falling(env):
    clock, _server, client, conn = env
    guard = {"proxy": "KR:999999", "lookback_minutes": 5, "min_return": -0.005}
    sc = _scanner(client, conn, clock, market_guard=guard)
    sc._proxy_tape.add("proxy", BOUNDARY - timedelta(minutes=6), 10_000.0)
    sc._proxy_tape.add("proxy", BOUNDARY - timedelta(seconds=1), 9_940.0)     # 5분에 -0.6%
    assert _enter(sc, clock) == [] and sc.stats.counter("skipped_market_drop") == 1
    nxt = BOUNDARY + timedelta(minutes=6)
    sc._proxy_tape.add("proxy", nxt - timedelta(seconds=1), 9_930.0)          # 이제는 잠잠하다
    assert len(_enter(sc, clock, nxt)) == 1
    # 지수 대용 종목은 가격만 조회한다. 사는 대상에는 넣지 않는다.
    sc.poll(clock.now())
    assert sc._proxy_tape.last("proxy") == BASE_PRICE and sc.tape.last("KR:999999") is None
    sc.close()
    # 백테스트의 필터와 같은 기준을 쓴다
    closes = {BOUNDARY: 9_940.0, BOUNDARY - timedelta(minutes=5): 10_000.0}
    assert engine.MarketFilter(closes=closes).blocks(BOUNDARY) is True
    assert engine.market_drop(9_960.0, 10_000.0, -0.005) is False
    assert engine.market_drop(None, 10_000.0, -0.005) is False       # 값이 없으면 막지 않는다


def test_holidays_are_not_treated_as_trading_days(env):
    clock, server, client, conn = env
    clock.set(BOUNDARY)
    sc = _scanner(client, conn, clock, calendar_fn=MarketInfo(client).calendar_kr)
    assert sc.in_session(BOUNDARY) is True and sc.holiday(BOUNDARY.date()) is False
    assert sc.in_session(BOUNDARY) is True
    assert server.calls["/api/v1/market-calendar/KR"] == 1          # 하루에 한 번만 묻는다
    sc.close()

    server.holiday = True
    sc = _scanner(client, conn, clock, calendar_fn=MarketInfo(client).calendar_kr)
    assert sc.in_session(BOUNDARY) is False and sc.holiday(BOUNDARY.date()) is True
    sc.close()
    # 일정을 확인하지 못하면 열리는 날로 보고 나중에 다시 묻는다
    server.fail_paths = {"/api/v1/market-calendar/KR"}
    sc = _scanner(client, conn, clock, calendar_fn=MarketInfo(client).calendar_kr)
    assert sc.in_session(BOUNDARY) is True and sc.stats.counter("calendar_errors") == 1
    server.fail_paths = set()
    assert sc.in_session(BOUNDARY + timedelta(minutes=1)) is True     # 아직 다시 묻지 않는다
    assert sc.in_session(BOUNDARY + timedelta(minutes=6)) is False    # 5분 뒤 다시 묻는다
    sc.close()


# ---- 1회 금액과 설정 지문 ----------------------------------------------------------
def test_a_share_costing_more_than_the_order_amount_is_not_bought(env):
    clock, _server, client, conn = env
    sc = _scanner(client, conn, clock, order_amount=50_000)
    assert _enter(sc, clock) == [] and sc.stats.counter("skipped_over_budget") == 1
    sc.close()


def test_entries_record_quantity_and_the_settings_fingerprint(env):
    clock, _server, client, conn = env
    sc = _scanner(client, conn, clock, order_amount=300_000, config_hash="abc123")
    pos = _enter(sc, clock)[0]
    assert pos.qty == 3                                   # 300,000 // 99,300
    row = conn.execute("select qty, config_hash from paper_trades").fetchone()
    assert (row["qty"], row["config_hash"]) == (3, "abc123")
    assert conn.execute("select config_hash from signals").fetchone()[0] == "abc123"
    sc.close()


def test_fingerprint_changes_only_when_the_rules_change():
    strategy, risk_cfg = _load_yaml("strategy.yaml"), _load_yaml("risk.yaml")
    base = engine.config_fingerprint(strategy, risk_cfg)
    assert len(base) == 12 and base == engine.config_fingerprint(strategy, risk_cfg)
    wider = dict(strategy, exit=dict(strategy["exit"], stop_loss_rate=-0.007))
    assert engine.config_fingerprint(wider, risk_cfg) != base
    cheaper = dict(strategy, costs=dict(strategy["costs"], sell_tax_rate_stock=0.0015))
    assert engine.config_fingerprint(cheaper, risk_cfg) != base
    other_loop = dict(strategy, realtime=dict(strategy["realtime"], workers=2))
    assert engine.config_fingerprint(other_loop, risk_cfg) == base     # 속도 설정은 무관
    # 1회 금액만 바꾼 것은 같은 규칙이다 (하루 손실 한도가 달라지지 않는 한)
    bigger = dict(risk_cfg, capital=dict(risk_cfg["capital"], max_order_amount_krw=500_000))
    assert engine.config_fingerprint(strategy, bigger) == base
    fewer = dict(risk_cfg, capital=dict(risk_cfg["capital"], max_daily_entries=2))
    assert engine.config_fingerprint(strategy, fewer) != base
