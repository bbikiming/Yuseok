"""실시간 스캐너: 가격 폴링 → 분 마감 탐지 → 가상 진입/청산.

지연을 줄이기 위한 구조:
1. 전 종목 현재가는 /prices 1호출로 받는다 (poll). 보유 포지션의 익절·손절은 여기서 본다.
2. 분봉(/candles)은 종목당 1호출이라 비싸다. 가격 테이프에서 "최근 창 안에 충분히 하락한
   종목"만 후보로 골라(prefilter) 분 마감 직후에 병렬로 조회한다.
3. 신호가 난 종목만 호가(/orderbook)를 조회해 최우선 매도호가로 가상 진입한다.

모든 단계의 소요 시간을 LatencyStats 에 기록한다. 실주문은 하지 않는다.

안전장치 (docs/IMPROVEMENT_PLAN.md A2~A5):
- 하루 손실 한도·연속 손실·API 오류가 쌓이면 새 진입을 멈춘다 (risk.DayGuard, 백테스트와 같은 코드).
- 그날의 횟수·쉬는 시간·한도 상태는 DB 의 연습 매매 기록에서 다시 만든다. 껐다 켜도 이어진다.
- 꺼져 있던 사이의 연습 매매는 1분봉으로 다시 계산해 확정한다 (불리한 쪽으로).
- 매수 유의사항(VI 등)이 있는 종목, 지수 대용 종목이 급락 중인 분, 휴장일에는 진입하지 않는다.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..api.client import TossApiError
from ..api.endpoints import MarketData
from ..backtest.engine import ExitParams, LimitParams, SessionParams, market_drop
from ..bars import Bar, from_api
from ..costs import CostModel, ceil_to_tick, floor_to_tick
from ..db import repository as repo
from ..risk import API_ERRORS, DayGuard
from ..strategy.detector import DetectorParams, Signal, evaluate
from .stats import LatencyStats
from .tape import PriceTape

ONE_MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class SymbolSpec:
    market: str
    code: str
    name: str | None = None
    security_type: str | None = None

    @property
    def id(self) -> str:
        return repo.symbol_id(self.market, self.code)


@dataclass
class Position:
    spec: SymbolSpec
    signal_id: str
    entry_time: datetime
    entry_price: float
    tp: float
    sl: float
    deadline: datetime
    cost: CostModel
    qty: int | None = None       # 1회 금액으로 살 수 있는 수량 (금액을 모르면 None)


@dataclass
class ClosedTrade:
    symbol_id: str
    signal_id: str
    entry_time: datetime
    entry_price: float
    exit_time: datetime
    exit_price: float
    result: str
    gross_rate: float
    net_rate: float
    qty: int | None = None


@dataclass
class _Shadow:
    """실제로 연습 매수했는지와 상관없이, 신호 하나를 여러 목표·손절 조합으로 따라가는 기록."""
    spec: SymbolSpec
    signal_id: str
    entry_time: datetime
    entry_price: float
    end: datetime                              # 보유 시간이 끝나는 시각 (또는 장 마감)
    variants: list[tuple[str, float, float]]   # (행 id, 목표가, 손절가)
    tries: int = 0


# 규칙 자체가 걸러낸 신호의 사유. 그 밖의 사유(하루 횟수, 쉬는 시간, 한도 등)는 위험 관리를 위해
# 스스로 건 제한이라, '규칙대로라면 샀을 신호'로 본다.
RULE_FILTERED = ("market_drop", "warning", "wide_spread", "too_late", "no_book")


@dataclass
class _DayState:
    day: Any = None
    entries: int = 0
    per_symbol: dict[str, int] = field(default_factory=dict)
    blocked_until: dict[str, datetime] = field(default_factory=dict)
    guard: DayGuard = field(default_factory=DayGuard)


def load_day_state(conn: sqlite3.Connection | None, day: Any, limits: LimitParams,
                   stop_loss_rate: float) -> _DayState:
    """그날의 진입 횟수·쉬는 시간·한도 상태를 DB 의 연습 매매 기록에서 다시 만든다.

    상태를 메모리에만 두면 프로그램을 껐다 켤 때 한도가 0부터 다시 시작한다.
    """
    state = _DayState(day=day, guard=DayGuard(limits.guard, stop_loss_rate))
    if conn is None:
        return state
    rows = conn.execute(
        "SELECT s.symbol_id, p.exit_time, p.result, p.pnl_rate FROM paper_trades p "
        "JOIN signals s ON s.id = p.signal_id WHERE substr(p.entry_time, 1, 10) = ? "
        "ORDER BY p.entry_time", (day.isoformat(),)).fetchall()
    for r in rows:
        state.entries += 1
        state.per_symbol[r["symbol_id"]] = state.per_symbol.get(r["symbol_id"], 0) + 1
    for r in sorted((r for r in rows if r["exit_time"]), key=lambda r: r["exit_time"]):
        if r["pnl_rate"] is not None:
            state.guard.record(float(r["pnl_rate"]))
        cooldown = (limits.after_loss_minutes if r["result"] == "LOSS"
                    else limits.after_trade_minutes)
        until = datetime.fromisoformat(r["exit_time"]) + timedelta(minutes=cooldown)
        sid = r["symbol_id"]
        state.blocked_until[sid] = max(state.blocked_until.get(sid, until), until)
    return state


def replay_exit(pos: Position, bars: list[Bar], end: datetime, upto: datetime,
                weak_win_rate: float, entry_bar_tp: bool = False,
                ) -> tuple[datetime, float, str] | None:
    """진입 뒤의 1분봉으로 청산을 다시 계산한다. upto 까지 청산이 없으면 None.

    지켜보지 못한 구간이므로 불리한 쪽으로 본다: 같은 봉에서 목표가와 손절가가 모두 닿으면
    손절, 진입한 봉의 고가는 목표가 도달로 치지 않는다 (진입 전에 찍힌 값일 수 있다).
    end: 보유 시간이 끝나는 시각(또는 장 마감). 그때까지 안 팔렸으면 직전 종가에 판 것으로 본다.
    entry_bar_tp: 진입한 봉의 고가도 목표가 도달로 친다. 분이 바뀐 직후에 진입한 경우에만 쓴다
    (그 봉의 고가는 진입 뒤에 찍힌 값이다. 백테스트의 가정과 같다).
    """
    entry_min = pos.entry_time.replace(second=0, microsecond=0)
    last_close: float | None = None
    for b in bars:
        if b.ts < entry_min:
            continue
        if b.ts >= upto:
            break
        bar_end = min(b.ts + ONE_MINUTE, end)
        if b.low <= pos.sl:
            ref = pos.sl if b.ts == entry_min else min(b.open, pos.sl)
            return bar_end, pos.cost.sell_fill(ref), "LOSS"
        if (b.ts > entry_min or entry_bar_tp) and b.high >= pos.tp:
            return bar_end, pos.tp, "WIN"
        last_close = b.close
    if upto < end:
        return None
    exit_price = pos.cost.sell_fill(last_close if last_close is not None else pos.entry_price)
    gross = exit_price / pos.entry_price - 1
    return end, exit_price, "WEAK_WIN" if gross >= weak_win_rate else "TIMEOUT"


class Scanner:
    def __init__(
        self,
        md: MarketData,
        symbols: list[SymbolSpec],
        det: DetectorParams,
        ex: ExitParams,
        session: SessionParams,
        limits: LimitParams,
        costs_cfg: dict[str, Any] | None = None,
        *,
        conn: sqlite3.Connection | None = None,
        workers: int = 4,
        prefilter: bool = True,
        prefilter_ratio: float = 0.7,
        candle_count: int = 30,
        max_spread_rate: float = 0.004,
        settle_seconds: float = 1.0,
        probe_interval_seconds: float = 0.15,
        candle_wait_seconds: float | None = None,
        max_probes: int = 30,
        warm_connections: int | None = None,
        speculative_books: int = 5,
        max_book_age_seconds: float = 0.3,
        max_signal_age_seconds: float = 10.0,
        near_poll_seconds: float | None = 0.2,
        near_barrier_rate: float = 0.002,
        warnings_fn=None,
        calendar_fn=None,
        market_guard: dict[str, Any] | None = None,
        order_amount: float | None = None,
        config_hash: str | None = None,
        shadow_variants: list[tuple[float, float]] | None = None,
        shadow_hash: str | None = None,
        now_fn=None,
        sleep=time.sleep,
        stats: LatencyStats | None = None,
    ):
        """warnings_fn(code): 매수 유의사항 목록 (StockInfo.warnings). 하나라도 있으면 사지 않는다.
        calendar_fn(): 오늘의 장 운영 정보 (MarketInfo.calendar_kr). 휴장일이면 쉰다.
        market_guard: {proxy, lookback_minutes, min_return}. 지수 대용 종목이 급락 중이면 쉰다.
        order_amount: 1회 주문 금액. 한 주 값이 이보다 비싸면 사지 않는다.
        config_hash: 지금 설정의 지문 (risk.fingerprint). 신호와 연습 매매에 함께 남긴다.
        shadow_variants: [(목표 비율, 손절 비율)]. 주면 그림자 추적을 켠다: 신호가 날 때마다
            (하루 횟수·쉬는 시간·한도 때문에 사지 않은 신호도) 이 조합들로 샀다면 어떻게
            끝났을지를 1분봉으로 계산해 shadow_trades 에 쌓는다. 연습 매매와는 따로 센다.
        shadow_hash: 신호를 고르는 규칙(탐지·거래 시간·비용·지수 가드)의 지문.
        """
        self.md = md
        self.symbols = symbols
        self.det, self.ex, self.session, self.limits = det, ex, session, limits
        self._costs_cfg = costs_cfg
        self.costs = {s.id: CostModel.from_config(costs_cfg, s.security_type) for s in symbols}
        self.conn = conn
        self.warnings_fn = warnings_fn
        self.calendar_fn = calendar_fn
        self.order_amount = order_amount
        self.config_hash = config_hash
        self.shadow_variants = list(shadow_variants or []) if conn is not None else []
        self.shadow_hash = shadow_hash
        self._shadow_open: dict[str, _Shadow] = {}     # 종목 id → 따라가는 중인 신호 (종목당 하나)
        self._market = market_guard or None
        self._proxy_code = str(self._market["proxy"]).split(":")[-1] if self._market else None
        self._proxy_tape = PriceTape(
            (int(self._market["lookback_minutes"]) + 2) * 60 if self._market else 60)
        self._cal_day: Any = None             # 장 운영 여부를 확인한 날짜
        self._cal_open = True
        self._cal_retry_at: datetime | None = None
        self._api_errors = 0                  # 연속으로 실패한 가격 조회 수
        self.last_quote_at: datetime | None = None   # 마지막으로 가격 조회에 성공한 시각
        self._api_pause_until: datetime | None = None
        self.prefilter = prefilter
        self.prefilter_ratio = prefilter_ratio
        self.candle_count = candle_count
        self.max_spread_rate = max_spread_rate
        # 직전 봉을 '확정'으로 보는 조건: 새 분의 봉이 보이거나, 분 마감 후 settle 이 지났을 때.
        # 유동성 있는 종목은 새 분의 첫 체결이 금방 나오므로 settle 을 다 기다리지 않는다.
        self.settle = timedelta(seconds=settle_seconds)
        self.probe_interval = probe_interval_seconds
        # 직전 봉이 끝내 안 보이면(그 1분에 체결 없음 / 반영 지연) 이 시간 뒤 포기한다.
        self.candle_wait = timedelta(
            seconds=candle_wait_seconds if candle_wait_seconds is not None
            else settle_seconds + 1.0
        )
        self.max_probes = max(1, max_probes)
        # 스레드 수 = 분봉 병렬 조회(workers) + 호가 선조회(speculative_books).
        # 호가 선조회가 분봉 조회 뒤에 줄 서면 왕복이 한 번 더 든다.
        self._pool_size = max(1, workers) + max(0, speculative_books) * (2 if warnings_fn else 1)
        # 사전 연결 수. 후보 1개가 연결 2~3개(분봉 + 호가 + 유의사항)를 쓴다. 기본 9개면 동시
        # 후보 3개까지 새 연결 없이 처리한다. 그보다 많은 동시 신호는 드물고, 더 늘리면 사전
        # 연결 요청 자체가 초당 한도를 넘길 수 있다.
        self.warm_connections = (min(self._pool_size, 9) if warm_connections is None
                                 else warm_connections)
        # 들고 있는 종목의 가격이 손절가·목표가에서 이 비율(진입가 대비) 안으로 들어오면
        # near_poll_seconds 간격으로 더 자주 확인한다. 멀리 있을 때는 한도를 아낀다.
        self.near_poll = near_poll_seconds
        self.near_rate = near_barrier_rate
        # 후보가 이 수 이하이면 분봉과 동시에 호가도 미리 조회한다 (왕복 1회 절약).
        self.speculative_books = speculative_books
        # 선조회한 호가가 이보다 오래됐으면(직전 봉 확정을 기다리느라) 진입 직전에 다시 조회한다.
        self.max_book_age = max_book_age_seconds
        # 분 마감 후 이 시간이 지나면 그 신호는 버린다. 늦은 진입은 다른 가격에 사는 것이라
        # 백테스트가 가정한 거래가 아니다 (시작 직후, API 지연, 429 대기 등).
        self.max_signal_age = timedelta(seconds=max_signal_age_seconds)
        self.now_fn = now_fn or (lambda: datetime.now(repo.KST))
        self.sleep = sleep
        self.stats = stats or LatencyStats()
        # 테이프 창 = 하락 판단 창 + 여유 2분
        self.tape = PriceTape((det.drop_window + 2) * 60)
        self.positions: dict[str, Position] = {}
        self.closed: list[ClosedTrade] = []
        self._state = _DayState()
        self._book_futures: dict[str, Future] = {}    # 이번 분 마감의 호가 선조회 (종목별 최신)
        self._warn_futures: dict[str, Future] = {}    # 이번 분 마감의 유의사항 선조회
        self._pool = ThreadPoolExecutor(max_workers=self._pool_size, thread_name_prefix="scan")
        if conn is not None:
            for s in symbols:
                repo.ensure_symbol(conn, s.market, s.code, s.name, s.security_type)
            conn.commit()

    def close(self) -> None:
        self._pool.shutdown(wait=True)

    # ---- 시간 창 -----------------------------------------------------------
    def _bounds(self, now: datetime) -> tuple[datetime, datetime, datetime, datetime]:
        day, tz = now.date(), now.tzinfo
        s_open = datetime.combine(day, self.session.open, tzinfo=tz)
        s_close = datetime.combine(day, self.session.close, tzinfo=tz)
        entry_from = s_open + timedelta(minutes=self.session.skip_open_minutes)
        entry_until = s_close - timedelta(minutes=self.session.skip_close_minutes)
        return s_open, s_close, entry_from, entry_until

    def in_session(self, now: datetime) -> bool:
        s_open, s_close, _, _ = self._bounds(now)
        if not (now.weekday() < 5 and s_open <= now < s_close):
            return False
        return self._trading_day(now)

    def _trading_day(self, now: datetime) -> bool:
        """오늘 장이 열리는가 (공휴일 확인). 하루에 한 번만 묻는다.

        확인하지 못하면 열리는 날로 보고 5분 뒤 다시 묻는다. 휴장일에는 가격이 움직이지 않아
        신호가 나지 않으므로, 모르는 채로 지켜봐도 잘못 사는 일은 없다.
        """
        if self.calendar_fn is None:
            return True
        day = now.date()
        if self._cal_day == day:
            return self._cal_open
        if self._cal_retry_at is not None and now < self._cal_retry_at:
            return True
        try:
            today = (self.calendar_fn() or {}).get("today") or {}
        except TossApiError:
            today = None
        if today is None or today.get("date") not in (None, day.isoformat()):
            self.stats.count("calendar_errors")
            self._cal_retry_at = now + timedelta(minutes=5)
            return True
        self._cal_day, self._cal_open = day, today.get("integrated") is not None
        return self._cal_open

    def holiday(self, day: Any) -> bool:
        """그날이 휴장일로 확인됐는가."""
        return self._cal_day == day and not self._cal_open

    def _roll_day(self, now: datetime) -> None:
        if self._state.day != now.date():
            self._state = load_day_state(self.conn, now.date(), self.limits,
                                         self.ex.stop_loss_rate)

    # ---- 안전 한도 ----------------------------------------------------------
    def entry_block(self, now: datetime) -> str | None:
        """새로 사지 않는 이유 (risk 의 상수). 없으면 None. 들고 있는 것의 청산은 계속한다."""
        halted = self._state.guard.halted()
        if halted:
            return halted
        if self._api_pause_until is not None and now < self._api_pause_until:
            return API_ERRORS
        return None

    def guard_status(self, now: datetime) -> dict[str, Any]:
        """화면용: 오늘 한도를 얼마나 썼는지와 멈춘 이유.

        다른 스레드(화면 요청)가 부르므로 DB 를 건드리지 않고 지금 상태만 읽는다.
        """
        state = self._state
        guard = (state.guard if state.day == now.date()
                 else DayGuard(self.limits.guard, self.ex.stop_loss_rate))
        out = guard.usage()
        if out["halted"] is None and self._api_pause_until is not None \
                and now < self._api_pause_until:
            out["halted"] = API_ERRORS
        return out

    def _note_api(self, ok: bool, now: datetime) -> None:
        """가격 조회의 성공·실패를 센다. 연속 실패가 한도에 닿으면 새 진입을 잠시 쉰다.

        조회가 끊긴 동안에는 가격 기록에 구멍이 생기고, 그 직후의 판단은 믿기 어렵다.
        """
        if ok:
            self._api_errors = 0
            self.last_quote_at = now      # 화면이 "가격을 몇 초 전에 확인했는지" 보여준다
            return
        self._api_errors += 1
        guard = self.limits.guard
        if 0 < guard.api_error_limit <= self._api_errors:
            self._api_pause_until = now + timedelta(minutes=guard.api_error_pause_minutes)

    # ---- 1) 가격 폴링 + 청산 감시 -------------------------------------------
    def poll(self, now: datetime | None = None) -> list[ClosedTrade]:
        now = now or self.now_fn()
        self._roll_day(now)
        t0 = time.perf_counter()
        codes = [s.code for s in self.symbols]
        if self._proxy_code and self._proxy_code not in codes:
            codes.append(self._proxy_code)      # 지수 대용 종목은 가격만 본다 (사지 않는다)
        rows: list[dict[str, Any]] = []
        for k in range(0, len(codes), 200):
            rows += self.md.prices(codes[k : k + 200]) or []
        self.stats.add("poll_fetch_ms", (time.perf_counter() - t0) * 1000)
        by_code = {s.code: s for s in self.symbols}
        for r in rows:
            if self._proxy_code and r.get("symbol") == self._proxy_code:
                self._proxy_tape.add("proxy", now, float(r["lastPrice"]))
            spec = by_code.get(r.get("symbol"))
            if spec is None:
                continue
            self.tape.add(spec.id, now, float(r["lastPrice"]))
            if r.get("timestamp"):
                age = (now - repo.parse_ts(r["timestamp"])).total_seconds() * 1000
                self.stats.add("price_age_ms", age)
        closed = self._check_exits(now)
        self.stats.add("poll_total_ms", (time.perf_counter() - t0) * 1000)
        return closed

    def _check_exits(self, now: datetime) -> list[ClosedTrade]:
        _, s_close, _, _ = self._bounds(now)
        closed = []
        for sid, pos in list(self.positions.items()):
            last = self.tape.last(sid)
            if last is None:
                continue
            if last <= pos.sl:
                exit_price, result = pos.cost.sell_fill(last), "LOSS"
            elif last >= pos.tp:
                exit_price, result = pos.tp, "WIN"      # 걸어둔 지정가 매도가 체결된 것으로 본다
            elif now >= pos.deadline or now >= s_close:
                exit_price = pos.cost.sell_fill(last)
                gross = exit_price / pos.entry_price - 1
                result = "WEAK_WIN" if gross >= self.ex.weak_win_rate else "TIMEOUT"
            else:
                continue
            closed.append(self._close_position(pos, now, exit_price, result))
        return closed

    def _close_position(self, pos: Position, now: datetime, exit_price: float,
                        result: str) -> ClosedTrade:
        sid = pos.spec.id
        trade = ClosedTrade(
            symbol_id=sid, signal_id=pos.signal_id, entry_time=pos.entry_time,
            entry_price=pos.entry_price, exit_time=now, exit_price=exit_price, result=result,
            gross_rate=exit_price / pos.entry_price - 1,
            net_rate=pos.cost.net_rate(pos.entry_price, exit_price), qty=pos.qty,
        )
        self.positions.pop(sid, None)
        self.closed.append(trade)
        cooldown = (self.limits.after_loss_minutes if result == "LOSS"
                    else self.limits.after_trade_minutes)
        self._state.blocked_until[sid] = now + timedelta(minutes=cooldown)
        self._state.guard.record(trade.net_rate)
        self._store_exit(pos.signal_id, now, exit_price, result, trade.net_rate)
        return trade

    def _store_exit(self, signal_id: str, when: datetime, exit_price: float | None,
                    result: str, net_rate: float | None) -> None:
        if self.conn is not None:
            self.conn.execute(
                "UPDATE paper_trades SET exit_time=?, exit_price=?, result=?, pnl_rate=? "
                "WHERE signal_id=?",
                (when.isoformat(), exit_price, result, net_rate, signal_id),
            )
            self.conn.commit()

    # ---- 재시작 복구 --------------------------------------------------------
    def _bars_since(self, spec: SymbolSpec, since: datetime,
                    max_pages: int = 12) -> tuple[list[Bar], bool]:
        """since 가 든 분부터의 1분봉과, 조회가 그 시각까지 거슬러 닿았는지."""
        start = since.replace(second=0, microsecond=0)
        found: dict[datetime, Bar] = {}
        before: str | None = None
        reached = False
        for _ in range(max_pages):
            page = self.md.candles(spec.code, "1m", 200, before) or {}
            got = from_api(page.get("candles") or [])
            for b in got:
                found[b.ts] = b
            if got and min(b.ts for b in got) <= start:
                reached = True
                break
            before = page.get("nextBefore")
            if not got or not before:
                break
        return [found[ts] for ts in sorted(found) if ts >= start], reached

    def recover_open_trades(self, now: datetime | None = None) -> dict[str, int]:
        """끝나지 않은 채 남은 연습 매매를 정리한다 (프로그램이 꺼졌던 경우).

        진입 뒤의 1분봉으로 청산을 다시 계산한다(replay_exit). 아직 보유 시간이 남았고 지금
        지켜보는 종목이면 이어서 감시한다. 그때의 분봉을 구할 수 없으면 '평가 불가(INVALID)'로
        닫는다. 지워서 없애지 않고 건수로 남겨야, 나쁠 때 끄는 습관이 기록을 좋게 만들지 못한다.
        반환하는 건수: closed(다시 계산해 확정), resumed(이어서 감시), invalid(평가 불가),
        pending(조회 실패 등으로 다음에 다시 시도)
        """
        now = now or self.now_fn()
        out = {"closed": 0, "resumed": 0, "invalid": 0, "pending": 0}
        if self.conn is None:
            return out
        rows = self.conn.execute(
            "SELECT p.signal_id, p.entry_time, p.entry_price, p.tp2_price, p.sl_price, p.qty, "
            "s.symbol_id, y.market, y.code, y.name, y.security_type FROM paper_trades p "
            "JOIN signals s ON s.id = p.signal_id JOIN symbols y ON y.id = s.symbol_id "
            "WHERE p.exit_time IS NULL ORDER BY p.entry_time").fetchall()
        watched = {s.id: s for s in self.symbols}
        for r in rows:
            sid = r["symbol_id"]
            if sid in self.positions or r["tp2_price"] is None or r["sl_price"] is None:
                continue
            spec = watched.get(sid) or SymbolSpec(r["market"], r["code"], r["name"],
                                                  r["security_type"])
            cost = self.costs.get(sid) or CostModel.from_config(self._costs_cfg,
                                                                spec.security_type)
            entry_time = datetime.fromisoformat(r["entry_time"])
            pos = Position(
                spec=spec, signal_id=r["signal_id"], entry_time=entry_time,
                entry_price=float(r["entry_price"]), tp=float(r["tp2_price"]),
                sl=float(r["sl_price"]),
                deadline=entry_time + timedelta(minutes=self.ex.max_hold_minutes),
                cost=cost, qty=r["qty"],
            )
            end = min(pos.deadline, self._bounds(entry_time)[1])
            try:
                bars, reached = self._bars_since(spec, entry_time)
            except TossApiError:
                self.stats.count("recover_errors")
                out["pending"] += 1          # 다음에 켤 때 다시 시도한다
                continue
            done = replay_exit(pos, bars, end, min(now, end), self.ex.weak_win_rate) \
                if reached else None
            if done is not None:
                when, exit_price, result = done
                self._store_exit(pos.signal_id, when, exit_price, result,
                                 cost.net_rate(pos.entry_price, exit_price))
                out["closed"] += 1
            elif now < end and sid in watched:
                self.positions[sid] = pos    # 아직 보유 시간 안이다: 이어서 지켜본다
                out["resumed"] += 1
            elif now >= end:
                self._store_exit(pos.signal_id, end, None, "INVALID", None)
                out["invalid"] += 1
            else:
                out["pending"] += 1          # 지금은 지켜보지 않는 종목: 시간이 지난 뒤 확정한다
        self._state = _DayState()            # 방금 확정한 결과를 넣어 오늘 상태를 다시 만든다
        self._load_shadows()
        return out

    # ---- 2) 분 마감 처리 ----------------------------------------------------
    def _limit_reason(self, spec: SymbolSpec, boundary: datetime) -> str | None:
        """이 종목을 지금 살 수 없는 이유 (스스로 건 제한). 없으면 None."""
        sid, st = spec.id, self._state
        if sid in self.positions:
            return "holding"
        if st.per_symbol.get(sid, 0) >= self.limits.max_symbol_entries_per_day:
            return "symbol_cap"
        if st.blocked_until.get(sid, boundary) > boundary:
            return "cooldown"
        return None

    def _dipped(self, spec: SymbolSpec, boundary: datetime) -> bool:
        """최근에 충분히 빠진 적이 있는가 (분봉을 조회할 가치가 있는가)."""
        if not self.prefilter or not self.tape.covered(spec.id, boundary):
            return True          # 워밍업 중에는 판단할 수 없으니 분봉을 직접 본다
        return self.tape.max_drawdown(spec.id) <= self.det.min_drop_rate * self.prefilter_ratio

    def _eligible(self, spec: SymbolSpec, boundary: datetime) -> bool:
        return self._limit_reason(spec, boundary) is None and self._dipped(spec, boundary)

    def _completed_bars(self, spec: SymbolSpec, boundary: datetime) -> list[Bar] | None:
        """방금 닫힌 봉(boundary-1분)까지의 당일 완성봉.

        분이 바뀐 직후에는 직전 봉이 아직 바뀔 수 있다(늦게 도착한 체결). 확정으로 보는 조건은
        (1) 새 분의 봉이 응답에 보이거나 (2) 분 마감 후 settle 이 지난 것. 둘 다 아니면
        probe_interval 간격으로 다시 조회한다.
        """
        s_open, s_close, _, _ = self._bounds(boundary)
        target = boundary - ONE_MINUTE
        for probe in range(self.max_probes):
            if probe > 0 and spec.id in self._book_futures:
                # 다시 조회할 때는 호가도 함께 새로 받는다. 직전 봉이 확정되는 순간의 호가를
                # 쓰기 위해서다 (기다리는 사이 낡은 호가로 진입가를 정하지 않게).
                self._book_futures[spec.id] = self._pool.submit(self._orderbook, spec)
            sent_elapsed = self.now_fn() - boundary    # 이 응답이 담는 시점은 요청 시각 이후다
            t0 = time.perf_counter()
            try:
                page = self.md.candles(spec.code, "1m", self.candle_count) or {}
            except TossApiError:
                self.stats.count("candle_errors")
                return None       # 데이터 오류 시 진입하지 않는다 (PRD E8)
            self.stats.add("candle_fetch_ms", (time.perf_counter() - t0) * 1000)
            bars = [b for b in from_api(page.get("candles") or []) if s_open <= b.ts < s_close]
            done = [b for b in bars if b.ts < boundary]
            has_target = bool(done) and done[-1].ts == target
            newer = any(b.ts >= boundary for b in bars)
            elapsed = self.now_fn() - boundary
            # settle 판정은 '요청을 보낸 시각'으로 한다. 응답 도착 시각으로 하면 settle 전에
            # 찍힌 스냅샷을 확정으로 받아들이게 된다.
            if has_target and (newer or sent_elapsed >= self.settle):
                self.stats.count("final_by_new_bar" if newer else "final_by_settle")
                self.stats.add("bar_final_age_ms", elapsed.total_seconds() * 1000)
                return done
            if newer and not has_target:
                break             # 새 분의 봉은 있는데 직전 봉이 없다 = 그 1분에 체결이 없었다
            if elapsed >= self.candle_wait or probe == self.max_probes - 1:
                break
            self.stats.count("candle_retries")
            pause = self.probe_interval
            to_settle = (self.settle - elapsed).total_seconds()
            if 0 < to_settle <= 2 * pause:
                pause = to_settle     # settle 직전의 헛조회를 건너뛰고 settle 시점에 맞춰 보낸다
            self.sleep(pause)
        self.stats.count("candle_stale")   # 직전 1분에 체결이 없었거나 API 반영이 늦음
        return None

    # ---- 사전 연결 ----------------------------------------------------------
    def expected_candidates(self, boundary: datetime) -> int:
        """boundary 의 분 마감에서 분봉을 조회하게 될 종목 수 (사전 연결 수를 정하는 데 쓴다)."""
        _, _, entry_from, entry_until = self._bounds(boundary)
        if not (entry_from <= boundary < entry_until):
            return 0
        if self._state.entries >= self.limits.max_daily_entries or self.entry_block(boundary):
            return 0
        return sum(1 for s in self.symbols if self._eligible(s, boundary))

    def connections_needed(self, boundary: datetime) -> int:
        """boundary 의 분 마감에서 동시에 쓸 연결 수: 후보 1개가 분봉 + 호가 (+ 유의사항)."""
        per_candidate = 3 if self.warnings_fn is not None else 2
        return per_candidate * self.expected_candidates(boundary)

    def warm(self, n: int | None = None) -> list[Future]:
        """분 마감 직전에 연결을 미리 맺어 둔다. 기다리지 않고 바로 돌아온다.

        분 마감 때는 분봉·호가를 동시에 조회하는데, 쉬던 연결이 닫혀 있으면 요청마다 TLS
        핸드셰이크가 붙는다. 가벼운 요청을 동시에 보내 연결을 열어 두면 그 비용이 빠진다.
        HTTP/2 는 연결 하나로 다중 요청을 보내므로 필요 없다.
        반환한 Future 는 벤치마크·테스트에서 완료를 기다릴 때만 쓴다.
        """
        n = self.warm_connections if n is None else min(n, self.warm_connections)
        if n <= 0 or getattr(self.md.client, "http_version", None) == "HTTP/2":
            return []

        def one() -> None:
            t0 = time.perf_counter()
            status = self.md.client.ping()
            if status is None:
                self.stats.count("warm_errors")
            elif status == 429:
                self.stats.count("warm_throttled")   # 잦으면 warm_connections 를 줄일 것
            self.stats.add("warm_ping_ms", (time.perf_counter() - t0) * 1000)

        self.stats.count("warm_pings", n)
        return [self._pool.submit(one) for _ in range(n)]

    def watch_interval(self, holding_interval: float) -> float:
        """들고 있는 동안 가격을 확인하는 간격.

        손절가나 목표가에 가까워진 종목이 있으면 near_poll 간격으로 줄인다. 손절이 늦게
        감지될수록 더 낮은 값에 팔게 되는데, 그 지연의 대부분이 이 간격이다.
        """
        if not self.near_poll or self.near_poll >= holding_interval:
            return holding_interval
        for sid, pos in self.positions.items():
            last = self.tape.last(sid)
            if last is None:
                continue
            band = pos.entry_price * self.near_rate
            if last - pos.sl <= band or pos.tp - last <= band:
                return self.near_poll
        return holding_interval

    def _wait_all(self, futures: list[Future], pump, pump_interval: float) -> None:
        """futures 가 끝날 때까지 기다린다. 포지션을 들고 있으면 그동안에도 pump(가격 폴링)를
        돌려 손절 감시가 멈추지 않게 한다."""
        pending = set(futures)
        while pending:
            watching = pump is not None and bool(self.positions)
            _, pending = wait(pending, timeout=pump_interval if watching else None)
            if pending and watching:
                pump()

    def on_minute_close(self, boundary: datetime, pump=None,
                        pump_interval: float = 0.5) -> list[Position]:
        """boundary(새 분의 시작 시각)에 방금 닫힌 봉으로 신호를 판단한다.

        pump: 조회를 기다리는 동안 주기적으로 부를 함수(보유 포지션의 손절 감시용).
        """
        self._roll_day(boundary)
        t0 = time.perf_counter()
        _, _, entry_from, entry_until = self._bounds(boundary)
        if not (entry_from <= boundary < entry_until):
            return []
        # 지금은 아무것도 사지 않는 이유 (전체에 해당). 그림자 추적이 꺼져 있으면 여기서 끝낸다.
        blocked: str | None = None
        if self._state.entries >= self.limits.max_daily_entries:
            blocked = "daily_cap"
        elif reason := self.entry_block(boundary):
            self.stats.count("skipped_halted")
            blocked = reason
        elif self._market_dropping(boundary):
            self.stats.count("skipped_market_drop")
            blocked = "market_drop"
        if blocked and not self.shadow_variants:
            return []
        real = [] if blocked else [s for s in self.symbols if self._eligible(s, boundary)]
        # 사지는 않지만 신호가 나는지는 지켜볼 종목 (그림자 추적): 종목 → 사지 않는 이유
        watch_only: dict[str, str] = {}
        if self.shadow_variants:
            taken = {s.id for s in real}
            for s in self.symbols:
                if s.id in taken or s.id in self._shadow_open or not self._dipped(s, boundary):
                    continue
                why = blocked or self._limit_reason(s, boundary)
                if why and why != "holding":
                    watch_only[s.id] = why
        candidates = real + [s for s in self.symbols if s.id in watch_only]
        if not blocked:
            self.stats.count("minute_closes")
            self.stats.count("candidates", len(real))
        if not candidates:
            self.stats.add("minute_close_ms", (time.perf_counter() - t0) * 1000)
            return []

        # 후보가 적으면 호가를 분봉과 동시에 조회해 둔다. 신호가 났을 때 왕복 1회를 아낀다.
        # (지켜보기만 하는 종목은 호가·유의사항을 조회하지 않는다. 사지 않을 것이므로.)
        self._book_futures = {}
        if len(real) <= self.speculative_books:
            self._book_futures = {s.id: self._pool.submit(self._orderbook, s) for s in real}
        self._warn_futures = {}
        if self.warnings_fn is not None and len(real) <= self.speculative_books:
            self._warn_futures = {s.id: self._pool.submit(self._clear_of_warnings, s)
                                  for s in real}
        candle_futures = [self._pool.submit(self._completed_bars, s, boundary)
                          for s in candidates]
        self._wait_all(candle_futures, pump, pump_interval)
        fetched = [f.result() for f in candle_futures]
        signals: list[tuple[SymbolSpec, Signal, list[Bar]]] = []
        for spec, bars in zip(candidates, fetched, strict=True):
            if not bars:
                continue
            sig = evaluate(bars, len(bars) - 1, self.det)
            if sig is None:
                continue
            if spec.id in watch_only:
                self._shadow(spec, sig, boundary, watch_only[spec.id])
            else:
                signals.append((spec, sig, bars))
        self.stats.add("detect_done_ms", (time.perf_counter() - t0) * 1000)

        opened: list[Position] = []
        if signals:
            signals.sort(key=lambda x: x[1].score, reverse=True)
            room = self.limits.max_daily_entries - self._state.entries
            for spec, sig, _ in signals[room:]:
                self._shadow(spec, sig, boundary, "daily_cap")
            signals = signals[:room]
            books: dict[str, dict[str, Any] | None] = {}
            refetch: dict[str, Future] = {}
            for spec, _, _ in signals:
                fut = self._book_futures.get(spec.id)
                book, fetched_at = fut.result() if fut is not None else (None, 0.0)
                if book is not None and time.perf_counter() - fetched_at <= self.max_book_age:
                    books[spec.id] = book
                else:
                    # 선조회가 없었거나 실패했거나, 직전 봉 확정을 기다리는 사이 낡았다.
                    if book is not None:
                        self.stats.count("book_refetched")
                    refetch[spec.id] = self._pool.submit(self._orderbook, spec)
            clear: dict[str, Future] = {}
            if self.warnings_fn is not None:
                for spec, _, _ in signals:
                    clear[spec.id] = (self._warn_futures.get(spec.id)
                                      or self._pool.submit(self._clear_of_warnings, spec))
            self._wait_all(list(refetch.values()) + list(clear.values()), pump, pump_interval)
            for sid, fut in refetch.items():
                books[sid] = fut.result()[0]
            for spec, sig, _ in signals:
                if spec.id in clear and not clear[spec.id].result():
                    self.stats.count("skipped_warning")
                    self._shadow(spec, sig, boundary, "warning")
                    continue      # 유의사항이 있거나 확인하지 못했다: 사지 않는다
                pos, why = self._open_position(spec, sig, books[spec.id], boundary, t0)
                if pos is not None:
                    opened.append(pos)
                    self._shadow(spec, sig, boundary, "entered", pos.entry_price)
                else:
                    self._shadow(spec, sig, boundary, why)

        if self.conn is not None:
            t_db = time.perf_counter()
            for spec, bars in zip(candidates, fetched, strict=True):
                if bars:
                    self._store_bars(spec, bars)
            self.conn.commit()
            self.stats.add("db_ms", (time.perf_counter() - t_db) * 1000)
        self.stats.add("minute_close_ms", (time.perf_counter() - t0) * 1000)
        return opened

    # ---- 그림자 추적 --------------------------------------------------------
    def _shadow(self, spec: SymbolSpec, sig: Signal, boundary: datetime, reason: str,
                entry_price: float | None = None) -> None:
        """신호 하나를 여러 목표·손절 조합으로 따라가기 시작한다 (가상, 주문 없음).

        reason: 'entered'(연습으로 샀다) 또는 사지 않은 이유. entry_price 를 모르면 방금 본
        가격에서 한 칸 비싸게 산 것으로 본다 (백테스트의 가정과 같다).
        결과는 보유 시간이 끝난 뒤 1분봉으로 계산한다 (resolve_shadows).
        """
        if not self.shadow_variants or spec.id in self._shadow_open:
            return
        cost = self.costs[spec.id]
        if entry_price is None:
            last = self.tape.last(spec.id)
            if last is None:
                return
            entry_price = cost.buy_fill(last)
        now = self.now_fn()
        end = min(now + timedelta(minutes=self.ex.max_hold_minutes), self._bounds(boundary)[1])
        signal_id = f"signal_{boundary:%Y%m%d_%H%M%S}_{spec.code}"
        if reason != "entered":      # 산 신호는 _open_position 이 이미 기록했다
            self.conn.execute(
                "INSERT OR IGNORE INTO signals(id, symbol_id, detected_at, strategy, entry_price, "
                "puddle_score, rule_passed, decision, reason, features_json, config_hash) "
                "VALUES (?,?,?,?,?,?,1,'SKIP',?,?,?)",
                (signal_id, spec.id, boundary.isoformat(), "puddle_rebound", entry_price,
                 sig.score, reason, json.dumps(sig.features), self.config_hash),
            )
        variants = []
        for k, (tp_rate, sl_rate) in enumerate(self.shadow_variants):
            row_id = f"sh_{signal_id}_{k}"
            tp = ceil_to_tick(entry_price * (1 + tp_rate), cost.security_type)
            sl = floor_to_tick(entry_price * (1 + sl_rate), cost.security_type)
            self.conn.execute(
                "INSERT OR REPLACE INTO shadow_trades(id, signal_id, symbol_id, reason, tp_rate, "
                "sl_rate, entry_time, entry_price, tp_price, sl_price, end_time, config_hash) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (row_id, signal_id, spec.id, reason, tp_rate, sl_rate, now.isoformat(),
                 entry_price, tp, sl, end.isoformat(), self.shadow_hash),
            )
            variants.append((row_id, tp, sl))
        self._shadow_open[spec.id] = _Shadow(spec, signal_id, now, entry_price, end, variants)
        self.stats.count("shadow_signals")

    def _load_shadows(self) -> None:
        """끝나지 않은 그림자 기록을 DB 에서 다시 읽는다 (프로그램을 다시 켠 경우)."""
        if self.conn is None or not self.shadow_variants:
            return
        rows = self.conn.execute(
            "SELECT h.id, h.signal_id, h.symbol_id, h.entry_time, h.entry_price, h.tp_price, "
            "h.sl_price, h.end_time, y.market, y.code, y.name, y.security_type "
            "FROM shadow_trades h JOIN symbols y ON y.id = h.symbol_id "
            "WHERE h.exit_time IS NULL ORDER BY h.entry_time, h.id").fetchall()
        watched = {s.id: s for s in self.symbols}
        for r in rows:
            sid = r["symbol_id"]
            sh = self._shadow_open.get(sid)
            if sh is None or sh.signal_id != r["signal_id"]:
                if sh is not None:
                    continue         # 한 종목에 하나만 따라간다. 뒤의 것은 다음에 켤 때 처리된다
                spec = watched.get(sid) or SymbolSpec(r["market"], r["code"], r["name"],
                                                      r["security_type"])
                self.costs.setdefault(sid, CostModel.from_config(self._costs_cfg,
                                                                 spec.security_type))
                sh = self._shadow_open[sid] = _Shadow(
                    spec, r["signal_id"], datetime.fromisoformat(r["entry_time"]),
                    float(r["entry_price"]), datetime.fromisoformat(r["end_time"]), [])
            sh.variants.append((r["id"], float(r["tp_price"]), float(r["sl_price"])))

    def resolve_shadows(self, now: datetime | None = None) -> int:
        """보유 시간이 끝난 그림자 기록의 결과를 1분봉으로 계산한다. 반환: 확정한 신호 수.

        백테스트와 같은 방식이다: 같은 봉에서 목표가와 손절가가 모두 닿으면 손절로 친다.
        분봉을 구하지 못하면 평가 불가(INVALID)로 닫는다.
        """
        now = now or self.now_fn()
        done = 0
        for sid, sh in list(self._shadow_open.items()):
            if now < sh.end + ONE_MINUTE + self.settle:      # 마지막 봉이 닫히고 반영될 때까지
                continue
            try:
                bars, reached = self._bars_since(sh.spec, sh.entry_time)
            except TossApiError:
                self.stats.count("shadow_errors")
                sh.tries += 1
                if sh.tries < 5:
                    continue                                 # 다음 분에 다시 시도한다
                bars, reached = [], False
            cost = self.costs[sid]
            for row_id, tp, sl in sh.variants:
                exit_price: float | None = None
                when, result, net = sh.end, "INVALID", None
                if reached:
                    pos = Position(sh.spec, sh.signal_id, sh.entry_time, sh.entry_price, tp, sl,
                                   sh.end, cost)
                    when, exit_price, result = replay_exit(
                        pos, bars, sh.end, sh.end, self.ex.weak_win_rate, entry_bar_tp=True)
                    net = cost.net_rate(sh.entry_price, exit_price)
                self.conn.execute(
                    "UPDATE shadow_trades SET exit_time=?, exit_price=?, result=?, pnl_rate=? "
                    "WHERE id=?", (when.isoformat(), exit_price, result, net, row_id))
            del self._shadow_open[sid]
            done += 1
        if done:
            self.conn.commit()
            self.stats.count("shadow_resolved", done)
        return done

    def _market_dropping(self, boundary: datetime) -> bool:
        """지수 대용 종목이 급락 중인가 (백테스트의 MarketFilter 와 같은 기준)."""
        if not self._market:
            return False
        past = boundary - timedelta(minutes=int(self._market["lookback_minutes"]))
        return market_drop(self._proxy_tape.at("proxy", boundary),
                           self._proxy_tape.at("proxy", past),
                           float(self._market["min_return"]))

    def _clear_of_warnings(self, spec: SymbolSpec) -> bool:
        """매수 유의사항(VI 발동, 투자경고, 단기과열 등)이 없는가. 확인하지 못하면 False.

        VI 가 걸리면 2분 동안 단일가로만 체결돼 손절가에 팔 수 없다. 응답의 날짜 단위가
        '일'이라 오늘 한 번이라도 걸린 종목은 그날 내내 남아 있을 수 있는데, 그대로 쉰다.
        """
        try:
            items = self.warnings_fn(spec.code) or []
        except TossApiError:
            self.stats.count("warning_errors")
            return False
        return not items

    def _orderbook(self, spec: SymbolSpec) -> tuple[dict[str, Any] | None, float]:
        """(호가, 받은 시각). 실패하면 (None, 시각) — 호가 없이는 진입하지 않는다 (PRD §16)."""
        t0 = time.perf_counter()
        try:
            book = self.md.orderbook(spec.code)
        except TossApiError:
            self.stats.count("orderbook_errors")
            return None, time.perf_counter()
        done = time.perf_counter()
        self.stats.add("orderbook_fetch_ms", (done - t0) * 1000)
        return book, done

    def _open_position(self, spec: SymbolSpec, sig: Signal, book: dict[str, Any] | None,
                       boundary: datetime, t0: float) -> tuple[Position | None, str]:
        """연습으로 산다. 사지 않았으면 (None, 이유)."""
        asks = [float(a["price"]) for a in (book or {}).get("asks") or []]
        bids = [float(b["price"]) for b in (book or {}).get("bids") or []]
        if not asks or not bids:
            return None, "no_book"
        ask, bid = min(asks), max(bids)
        spread = (ask - bid) / ((ask + bid) / 2)
        if spread > self.max_spread_rate:
            self.stats.count("skipped_wide_spread")
            return None, "wide_spread"
        cost = self.costs[spec.id]
        now = self.now_fn()
        if now - boundary > self.max_signal_age:
            self.stats.count("skipped_too_late")
            return None, "too_late"
        entry_price = ask          # 시장가 매수는 최우선 매도호가에 체결된다고 본다
        qty = None
        if self.order_amount is not None:
            qty = int(self.order_amount // entry_price)
            if qty < 1:            # 한 주가 1회 금액보다 비싸다: 금액 한도를 넘겨 사지 않는다
                self.stats.count("skipped_over_budget")
                return None, "over_budget"
        latency_ms = (time.perf_counter() - t0) * 1000
        signal_id = f"signal_{boundary:%Y%m%d_%H%M%S}_{spec.code}"
        pos = Position(
            spec=spec, signal_id=signal_id, entry_time=now, entry_price=entry_price,
            tp=ceil_to_tick(entry_price * (1 + self.ex.take_profit_rate), cost.security_type),
            sl=floor_to_tick(entry_price * (1 + self.ex.stop_loss_rate), cost.security_type),
            deadline=now + timedelta(minutes=self.ex.max_hold_minutes), cost=cost, qty=qty,
        )
        self.positions[spec.id] = pos
        self._state.entries += 1
        self._state.per_symbol[spec.id] = self._state.per_symbol.get(spec.id, 0) + 1
        self.stats.add("decision_ms", latency_ms)
        if self.conn is not None:
            self.conn.execute(
                "INSERT OR REPLACE INTO signals(id, symbol_id, detected_at, strategy, "
                "entry_price, puddle_score, rule_passed, decision, reason, features_json, "
                "decision_latency_ms, spread_rate, config_hash) "
                "VALUES (?,?,?,?,?,?,1,'PAPER_ENTRY',?,?,?,?,?)",
                (signal_id, spec.id, boundary.isoformat(), "puddle_rebound", entry_price,
                 sig.score, ",".join(k for k, v in sig.conditions.items() if v),
                 json.dumps(sig.features), latency_ms, spread, self.config_hash),
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO paper_trades(id, signal_id, entry_time, entry_price, "
                "tp2_price, sl_price, qty, config_hash) VALUES (?,?,?,?,?,?,?,?)",
                (f"pt_{signal_id}", signal_id, now.isoformat(), entry_price, pos.tp, pos.sl,
                 qty, self.config_hash),
            )
        return pos, "entered"

    def _store_bars(self, spec: SymbolSpec, bars: list[Bar]) -> None:
        self.conn.executemany(
            "INSERT OR IGNORE INTO candles(id, symbol_id, interval, timestamp, open, high, low, "
            "close, volume) VALUES (?,?,?,?,?,?,?,?,?)",
            [(f"{spec.id}|1m|{b.ts.isoformat()}", spec.id, "1m", b.ts.isoformat(),
              b.open, b.high, b.low, b.close, int(b.volume)) for b in bars],
        )

    # ---- 3) 루프 ------------------------------------------------------------
    def run(self, stop: threading.Event, poll_interval: float = 2.0, on_event=None,
            poll_interval_holding: float | None = 0.5, probe_start_seconds: float = 0.1,
            warm_lead_seconds: float = 2.0) -> None:
        """장중 반복.

        - poll_interval 마다 가격 폴링. 포지션 보유 중에는 poll_interval_holding 으로 더 자주
          보고, 손절가·목표가에 가까워지면 near_poll_seconds 로 더 줄인다 (watch_interval).
          손절 감지 지연 = 폴링 간격 + 응답 시간.
        - 분이 바뀌면 probe_start_seconds 뒤부터 후보 종목의 분봉을 조회한다. 직전 봉이
          확정될 때까지의 대기는 _completed_bars 가 처리한다.
        - 분 마감 warm_lead_seconds 전에 연결을 미리 맺는다.
        """
        done_boundary: datetime | None = None
        warmed_for: datetime | None = None
        holding_interval = (min(poll_interval, poll_interval_holding)
                            if poll_interval_holding else poll_interval)
        announced: str | None = None       # 마지막으로 알린 '새로 사지 않는 이유'
        shadow_checked: datetime | None = None
        session_day = closed_day = None    # 장중이었던 날 / 마감을 알린 날

        def pump() -> None:
            """분 마감 조회를 기다리는 동안의 가격 폴링 (손절 감시)."""
            try:
                for trade in self.poll(self.now_fn()):
                    if on_event:
                        on_event("exit", trade)
                self._note_api(True, self.now_fn())
            except TossApiError:
                self.stats.count("loop_errors")
                self._note_api(False, self.now_fn())

        recovered = self.recover_open_trades(self.now_fn())
        if on_event and any(recovered.values()):
            on_event("recovered", recovered)

        while not stop.is_set():
            now = self.now_fn()
            if self.in_session(now):
                session_day = now.date()
                try:
                    for trade in self.poll(now):
                        if on_event:
                            on_event("exit", trade)
                    self._note_api(True, now)
                    boundary = now.replace(second=0, microsecond=0)
                    since = (now - boundary).total_seconds()
                    if boundary != done_boundary and since >= probe_start_seconds:
                        done_boundary = boundary
                        if since > self.max_signal_age.total_seconds():
                            # 시작 직후이거나 루프가 밀린 경우: 이미 오래된 봉은 건너뛴다.
                            self.stats.count("stale_boundaries_skipped")
                        else:
                            for pos in self.on_minute_close(
                                    boundary, pump, self.watch_interval(holding_interval)):
                                if on_event:
                                    on_event("entry", pos)
                    next_boundary = boundary + ONE_MINUTE
                    if (warm_lead_seconds > 0 and warmed_for != next_boundary
                            and 60.0 - since <= warm_lead_seconds):
                        warmed_for = next_boundary
                        # 다음 분 마감에 조회할 종목이 있을 때만, 필요한 만큼만 연다.
                        self.warm(self.connections_needed(next_boundary))
                except TossApiError as exc:
                    self.stats.count("loop_errors")
                    self._note_api(False, now)
                    if on_event:
                        on_event("error", exc)
                block = self.entry_block(self.now_fn())
                if block != announced:
                    announced = block
                    if on_event:
                        on_event("halt" if block else "resume", block)
            elif session_day == now.date() and closed_day != session_day and not self.positions:
                # 오늘 장이 끝났다. 하루에 한 번만 알린다 (하루 정리 알림에 쓴다).
                closed_day = session_day
                if on_event:
                    on_event("close", session_day)
            minute = now.replace(second=0, microsecond=0)
            if self._shadow_open and minute != shadow_checked and not self.positions:
                # 1분에 한 번만, 장이 끝난 뒤에도 확정한다. 분봉 조회가 이 루프를 잠깐 붙잡으므로
                # 연습 매매를 들고 있는 동안에는 미룬다 (손절 감시가 먼저다).
                shadow_checked = minute
                self.resolve_shadows(self.now_fn())
            interval = (self.watch_interval(holding_interval) if self.positions
                        else poll_interval)
            stop.wait(self._next_wait(self.now_fn(), done_boundary, interval,
                                      probe_start_seconds, warm_lead_seconds, warmed_for))

    @staticmethod
    def _next_wait(now: datetime, done_boundary: datetime | None, poll_interval: float,
                   probe_start_seconds: float, warm_lead_seconds: float = 0.0,
                   warmed_for: datetime | None = None) -> float:
        """다음 깨어날 때까지의 시간. 분 마감 처리·사전 연결 시점을 놓치지 않게 맞춘다."""
        boundary = now.replace(second=0, microsecond=0)
        since = (now - boundary).total_seconds()
        if boundary != done_boundary and since < probe_start_seconds:
            target = probe_start_seconds - since               # 이번 분 마감 처리 시점까지
        else:
            # 이번 분은 처리했거나, 처리 시점이 지났는데 못 한 경우(장 시간 외, 폴링 실패).
            # 후자를 '즉시 재시도'로 두면 초당 100회 헛돈다 → 폴링 간격으로 다시 시도한다.
            target = 60.0 - since + probe_start_seconds        # 다음 분 마감
            if warm_lead_seconds > 0 and warmed_for != boundary + ONE_MINUTE:
                lead = 60.0 - since - warm_lead_seconds        # 사전 연결 시점
                if lead > 0:
                    target = min(target, lead)
        return max(0.01, min(poll_interval, target))
