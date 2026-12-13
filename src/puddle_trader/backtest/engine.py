"""백테스트 엔진: 1분봉을 시간순으로 리플레이해 가상 체결을 만든다.

체결 가정은 일부러 불리하게 잡는다 (낙관적 백테스트는 실거래에서 깨진다).
- 진입: 신호가 난 봉이 닫힌 뒤 **다음 봉 시가**에 시장가 매수 (+slippage 틱)
- 익절: 목표가 지정가 매도. 봉 고가가 목표가 이상이면 목표가에 체결
- 손절: 봉 저가가 손절가 이하이면 시장가 매도 (손절가 또는 갭 시가에서 -slippage 틱)
- 같은 봉에서 익절·손절이 모두 닿으면 **손절 우선** (1분봉 안의 순서를 알 수 없으므로)
- 보유시간 초과 또는 장 마감 임박 시 그 봉 종가에 시장가 청산
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from ..bars import Bar
from ..costs import CostModel, ceil_to_tick, floor_to_tick
from ..risk import DayGuard, GuardParams, fingerprint
from ..strategy.detector import DetectorParams, evaluate


@dataclass(frozen=True)
class ExitParams:
    take_profit_rate: float = 0.009
    stop_loss_rate: float = -0.005
    max_hold_minutes: int = 15
    weak_win_rate: float = 0.003     # 시간청산인데 이 이상 벌었으면 WEAK_WIN
    # 진입 체결가 가정 (지연 민감도 확인용):
    #   open  = 다음 봉 시가 (신호 직후 수 초 안에 체결)
    #   mid   = 다음 봉 시가·종가의 중간 (평균 30초쯤 늦게 체결)
    #   worst = 다음 봉 고가 (1분 안에서 가장 불리하게 체결)
    entry_model: str = "open"
    # 목표가 체결 가정: 고가가 목표가를 이만큼(호가 칸) 지나쳐야 팔린 것으로 본다.
    # 0 = 닿기만 하면 체결(낙관적). 1 로 두고도 남는지를 판정에서 따로 확인한다.
    tp_through_ticks: int = 0

    @classmethod
    def from_config(cls, strategy_cfg: dict[str, Any] | None) -> ExitParams:
        ex = (strategy_cfg or {}).get("exit", {})
        return cls(
            take_profit_rate=float(ex.get("take_profit_2_rate", 0.009)),
            stop_loss_rate=float(ex.get("stop_loss_rate", -0.005)),
            max_hold_minutes=int(ex.get("max_hold_minutes", 15)),
        )


@dataclass(frozen=True)
class SessionParams:
    open: time = time(9, 0)
    close: time = time(15, 20)       # 종가 단일가 시작 전까지만 거래
    skip_open_minutes: int = 10      # 장 시작 직후 신규 진입 금지
    skip_close_minutes: int = 20     # 장 마감 직전 신규 진입 금지
    max_entry_gap_minutes: int = 3   # 신호 봉과 다음 봉 사이가 이보다 벌어지면 진입 안 함

    @classmethod
    def from_config(cls, strategy_cfg: dict[str, Any] | None) -> SessionParams:
        s = (strategy_cfg or {}).get("session", {})
        return cls(
            open=time.fromisoformat(s.get("open", "09:00")),
            close=time.fromisoformat(s.get("close", "15:20")),
            skip_open_minutes=int(s.get("skip_open_minutes", 10)),
            skip_close_minutes=int(s.get("skip_close_minutes", 20)),
        )


@dataclass(frozen=True)
class LimitParams:
    max_symbol_entries_per_day: int = 2
    max_daily_entries: int = 5
    after_loss_minutes: int = 30
    after_trade_minutes: int = 10
    # 하루 손실 한도·연속 손실 정지·API 오류 정지 (risk.GuardParams). 기본은 꺼짐.
    guard: GuardParams = field(default_factory=GuardParams)

    @classmethod
    def from_config(cls, risk_cfg: dict[str, Any] | None,
                    strategy_cfg: dict[str, Any] | None = None) -> LimitParams:
        """strategy_cfg 를 함께 주면 안전 한도(guard)도 설정에서 읽는다."""
        r = risk_cfg or {}
        cap, cd = r.get("capital", {}), r.get("cooldown", {})
        return cls(
            max_symbol_entries_per_day=int(cap.get("max_symbol_entries_per_day", 2)),
            max_daily_entries=int(cap.get("max_daily_entries", 5)),
            after_loss_minutes=int(cd.get("after_loss_minutes", 30)),
            after_trade_minutes=int(cd.get("after_trade_minutes", 10)),
            guard=(GuardParams.from_config(r, strategy_cfg) if strategy_cfg is not None
                   else GuardParams()),
        )


@dataclass(frozen=True)
class MarketFilter:
    """지수 대용 종목이 급락 중이면 진입하지 않는다 (PRD E1)."""
    closes: dict[datetime, float]    # 대용 종목 1분봉 종가 (ts → close)
    lookback_minutes: int = 5
    min_return: float = -0.005       # lookback 수익률이 이보다 낮으면 급락으로 본다

    def blocks(self, ts: datetime) -> bool:
        return market_drop(self.closes.get(ts),
                           self.closes.get(ts - timedelta(minutes=self.lookback_minutes)),
                           self.min_return)

    @classmethod
    def params_from_config(cls, strategy_cfg: dict[str, Any] | None) -> dict[str, Any] | None:
        """strategy.yaml 의 market_guard. 꺼져 있으면 None."""
        g = (strategy_cfg or {}).get("market_guard") or {}
        if not g.get("enabled", False) or not g.get("proxy"):
            return None
        return {"proxy": str(g["proxy"]), "lookback_minutes": int(g.get("lookback_minutes", 5)),
                "min_return": float(g.get("min_return", -0.005))}


def market_drop(now: float | None, past: float | None, min_return: float) -> bool:
    """지수 대용 종목이 급락 중인가. 실시간 감시와 백테스트가 같은 기준을 쓴다.

    now: 판단 시점의 가격, past: lookback 전의 가격. 값이 없으면 판단을 보류한다(막지 않음).
    """
    if now is None or past is None or past <= 0:
        return False
    return now / past - 1 < min_return


def params_fingerprint(det: DetectorParams, ex: ExitParams, session: SessionParams,
                       limits: LimitParams, costs_cfg: dict[str, Any] | None,
                       market_guard: dict[str, Any] | None) -> str:
    """거래를 고르고 손익을 정하는 값들의 지문 (risk.fingerprint).

    한도는 설정값 그대로가 아니라 실제로 적용되는 값을 넣는다. 예를 들어 1회 금액만 바꿨고
    그것이 하루 손실 한도를 바꾸지 않았다면, 같은 규칙으로 본다.
    """
    rules = {
        "max_symbol_entries_per_day": limits.max_symbol_entries_per_day,
        "max_daily_entries": limits.max_daily_entries,
        "after_loss_minutes": limits.after_loss_minutes,
        "after_trade_minutes": limits.after_trade_minutes,
        "daily_loss_rate": limits.guard.daily_loss_rate(ex.stop_loss_rate),
        "max_consecutive_losses": limits.guard.max_consecutive_losses,
    }
    return fingerprint(det, ex, session, rules, costs_cfg or {}, market_guard or {})


def detect_fingerprint(strategy_cfg: dict[str, Any] | None) -> str:
    """신호를 고르는 규칙(탐지 조건, 거래 시간, 비용, 지수 급락 가드)만의 지문.

    목표가·손절가·하루 한도는 넣지 않는다. 그림자 추적은 같은 신호를 여러 목표·손절 조합으로
    따라가므로, 그 값들이 바뀌어도 쌓인 기록을 계속 쓸 수 있어야 한다.
    """
    return fingerprint(DetectorParams.from_config(strategy_cfg),
                       SessionParams.from_config(strategy_cfg),
                       (strategy_cfg or {}).get("costs") or {},
                       MarketFilter.params_from_config(strategy_cfg) or {})


def shadow_variants(strategy_cfg: dict[str, Any] | None) -> list[tuple[float, float]]:
    """그림자 추적으로 따라갈 (목표 비율, 손절 비율) 조합: 지금 설정 + 그리드의 조합.

    strategy.yaml 의 shadow.enabled 가 꺼져 있으면 빈 목록.
    """
    cfg = strategy_cfg or {}
    if not (cfg.get("shadow") or {}).get("enabled", False):
        return []
    ex = ExitParams.from_config(cfg)
    out = [(round(ex.take_profit_rate, 6), round(ex.stop_loss_rate, 6))]
    for tp, sl in ((cfg.get("backtest") or {}).get("grid") or {}).get("tp_sl") or []:
        pair = (round(float(tp), 6), round(float(sl), 6))
        if pair not in out:
            out.append(pair)
    return out


def apply_combo(strategy_cfg: dict[str, Any] | None, combo: dict[str, Any]) -> dict[str, Any]:
    """그리드의 조합 하나를 설정에 적용한 새 strategy 설정 (원본은 건드리지 않는다).

    과거로 시험이 통과시킨 조합과, 연습 매매가 실제로 쓰는 설정이 같은지를 지문으로
    비교할 때와, 그 조합으로 연습하도록 설정을 바꿀 때 쓴다.
    """
    cfg = dict(strategy_cfg or {})
    cfg["exit"] = dict(cfg.get("exit") or {},
                       take_profit_2_rate=float(combo["take_profit_rate"]),
                       stop_loss_rate=float(combo["stop_loss_rate"]))
    cfg["puddle"] = dict(cfg.get("puddle") or {},
                         min_drop_rate=float(combo["min_drop_rate"]),
                         max_drop_rate=float(combo["max_drop_rate"]))
    cfg["session"] = dict(cfg.get("session") or {},
                          skip_open_minutes=int(combo["skip_open_minutes"]))
    guard = dict(cfg.get("market_guard") or {}, enabled=bool(combo["market_filter"]))
    guard.setdefault("proxy", (cfg.get("backtest") or {}).get("market_proxy"))
    cfg["market_guard"] = guard
    return cfg


def combo_patch(combo: dict[str, Any],
                strategy_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """apply_combo 와 같은 변경을 local.yaml 에 쓸 patch 로."""
    applied = apply_combo(strategy_cfg, combo)["market_guard"]
    guard = {"enabled": bool(combo["market_filter"])}
    if guard["enabled"] and applied.get("proxy"):
        guard["proxy"] = applied["proxy"]          # 설정에 대용 종목이 없으면 시험한 것을 쓴다
    return {"strategy": {
        "exit": {"take_profit_2_rate": float(combo["take_profit_rate"]),
                 "stop_loss_rate": float(combo["stop_loss_rate"])},
        "puddle": {"min_drop_rate": float(combo["min_drop_rate"]),
                   "max_drop_rate": float(combo["max_drop_rate"])},
        "session": {"skip_open_minutes": int(combo["skip_open_minutes"])},
        "market_guard": guard,
    }}


def config_fingerprint(strategy_cfg: dict[str, Any] | None,
                       risk_cfg: dict[str, Any] | None) -> str:
    """지금 설정 파일 그대로의 지문. 연습 매매가 어떤 설정으로 한 것인지 가리는 데 쓴다."""
    return params_fingerprint(
        DetectorParams.from_config(strategy_cfg), ExitParams.from_config(strategy_cfg),
        SessionParams.from_config(strategy_cfg), LimitParams.from_config(risk_cfg, strategy_cfg),
        (strategy_cfg or {}).get("costs"), MarketFilter.params_from_config(strategy_cfg))


@dataclass
class Trade:
    symbol_id: str
    signal_time: str
    entry_time: str
    entry_price: float
    exit_time: str
    exit_price: float
    result: str                      # WIN / LOSS / TIMEOUT / WEAK_WIN
    gross_rate: float
    net_rate: float
    puddle_score: float
    features: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SignalCache:
    """같은 봉·같은 탐지 조건의 신호 판단을 한 번만 계산해 둔다.

    그리드는 목표가·손절가·장세 필터만 다른 조합을 여러 번 돌리는데, 신호가 났는지는
    그 값들과 무관하다 (봉과 탐지 조건만으로 정해진다). 계산 시간의 대부분이 이 판단이라,
    조합 사이에 결과를 나눠 쓰면 같은 결과를 훨씬 빨리 얻는다.
    """

    def __init__(self) -> None:
        self._days: dict[tuple, list[tuple[int, Any]]] = {}

    def signals(self, symbol_id: str, day: date, det: DetectorParams, session: SessionParams,
                bars: list[Bar]) -> list[tuple[int, Any]]:
        """그 종목·그 날의 신호 목록. 탐지 조건이나 거래 시간이 다르면 따로 둔다."""
        key = (symbol_id, day, repr(det), session.open, session.close)
        found = self._days.get(key)
        if found is None:
            found = self._days[key] = day_signals(bars, det)
        return found


def day_signals(bars: list[Bar], det: DetectorParams) -> list[tuple[int, Any]]:
    """하루치 봉에서 신호가 난 곳: [(봉 번호, 신호)]. 마지막 봉은 다음 봉이 없어 제외한다."""
    return [(i, sig) for i in range(len(bars) - 1)
            if (sig := evaluate(bars, i, det)) is not None]


def _at(day: date, t: time, tz) -> datetime:
    return datetime.combine(day, t, tzinfo=tz)


def simulate_day(
    symbol_id: str,
    bars: list[Bar],
    det: DetectorParams,
    ex: ExitParams,
    session: SessionParams,
    cost: CostModel,
    limits: LimitParams | None = None,
    market_filter: MarketFilter | None = None,
    cache: SignalCache | None = None,
) -> list[Trade]:
    """한 종목의 하루치 1분봉(시간순, 완성봉)으로 거래를 시뮬레이션한다."""
    limits = limits or LimitParams()
    if len(bars) < 2:
        return []
    day, tz = bars[0].ts.date(), bars[0].ts.tzinfo
    session_open, session_close = _at(day, session.open, tz), _at(day, session.close, tz)
    entry_from = session_open + timedelta(minutes=session.skip_open_minutes)
    entry_until = session_close - timedelta(minutes=session.skip_close_minutes)
    bars = [b for b in bars if session_open <= b.ts < session_close]

    signals = (cache.signals(symbol_id, day, det, session, bars) if cache is not None
               else day_signals(bars, det))
    one_minute = timedelta(minutes=1)
    max_gap = timedelta(minutes=session.max_entry_gap_minutes)
    trades: list[Trade] = []
    blocked_until = entry_from
    next_free = 0                    # 이 봉 번호부터 다시 진입할 수 있다 (보유 중에는 건너뛴다)
    for i, signal in signals:
        if len(trades) >= limits.max_symbol_entries_per_day:
            break
        if i < next_free:
            continue
        sig_bar = bars[i]
        sig_close_ts = sig_bar.ts + one_minute
        if sig_close_ts < blocked_until or sig_close_ts >= entry_until:
            continue
        nxt = bars[i + 1]
        if nxt.ts - sig_bar.ts > max_gap or (market_filter and market_filter.blocks(sig_bar.ts)):
            continue

        if ex.entry_model == "worst":
            ref = nxt.high
        elif ex.entry_model == "mid":
            ref = ceil_to_tick((nxt.open + nxt.close) / 2, cost.security_type)
        else:
            ref = nxt.open
        entry_price = cost.buy_fill(ref)
        tp = ceil_to_tick(entry_price * (1 + ex.take_profit_rate), cost.security_type)
        sl = floor_to_tick(entry_price * (1 + ex.stop_loss_rate), cost.security_type)
        deadline = nxt.ts + timedelta(minutes=ex.max_hold_minutes)
        tp_extra = ex.tp_through_ticks * cost.tick(tp) if ex.tp_through_ticks else 0.0

        j = i + 1
        while True:
            b = bars[j]
            last = j == len(bars) - 1
            if b.low <= sl:
                exit_price, result = cost.sell_fill(min(b.open, sl)), "LOSS"
            elif b.high >= tp + tp_extra:
                exit_price, result = tp, "WIN"
            elif last or b.ts + timedelta(minutes=1) >= deadline:
                exit_price = cost.sell_fill(b.close)
                gross = exit_price / entry_price - 1
                result = "WEAK_WIN" if gross >= ex.weak_win_rate else "TIMEOUT"
            else:
                j += 1
                continue
            break

        trades.append(
            Trade(
                symbol_id=symbol_id,
                signal_time=sig_bar.ts.isoformat(),
                entry_time=nxt.ts.isoformat(),
                entry_price=entry_price,
                exit_time=bars[j].ts.isoformat(),
                exit_price=exit_price,
                result=result,
                gross_rate=exit_price / entry_price - 1,
                net_rate=cost.net_rate(entry_price, exit_price),
                puddle_score=signal.score,
                features=signal.features,
            )
        )
        cooldown = limits.after_loss_minutes if result == "LOSS" else limits.after_trade_minutes
        blocked_until = bars[j].ts + timedelta(minutes=1 + cooldown)
        next_free = j + 1
    return trades


def apply_day_limits(trades: list[Trade], limits: LimitParams,
                     stop_loss_rate: float = -0.005) -> list[Trade]:
    """전 종목을 합쳐 하루 단위 한도를 적용한다: 진입 횟수, 손실 한도, 연속 손실.

    진입 순서대로 보면서, 그 진입 시각 전에 이미 끝난 거래만으로 한도를 판단한다
    (실시간 감시가 아는 정보와 같다). 한도에 닿은 뒤의 진입은 버린다.
    """
    by_day: dict[str, list[Trade]] = {}
    for t in sorted(trades, key=lambda t: t.entry_time):
        by_day.setdefault(t.entry_time[:10], []).append(t)
    kept: list[Trade] = []
    for day_trades in by_day.values():
        guard = DayGuard(limits.guard, stop_loss_rate)
        entered = 0
        waiting: list[tuple[datetime, Trade]] = []       # 아직 반영하지 않은 (끝난 시각, 거래)
        for t in day_trades:
            entry = datetime.fromisoformat(t.entry_time)
            waiting.sort(key=lambda x: x[0])
            while waiting and waiting[0][0] <= entry:
                guard.record(waiting.pop(0)[1].net_rate)
            if entered >= limits.max_daily_entries or guard.halted():
                continue
            entered += 1
            kept.append(t)
            # 청산은 그 봉 안에서 일어난다. 봉이 끝난 시각부터 알 수 있다고 본다.
            waiting.append((datetime.fromisoformat(t.exit_time) + timedelta(minutes=1), t))
    return kept


def apply_daily_cap(trades: list[Trade], max_daily_entries: int) -> list[Trade]:
    """전 종목 합산 하루 진입 횟수 제한: 그날 먼저 진입한 순서대로 남긴다."""
    return apply_day_limits(trades, LimitParams(max_daily_entries=max_daily_entries))


def run(
    data: dict[str, dict[date, list[Bar]]],
    costs: dict[str, CostModel],
    det: DetectorParams,
    ex: ExitParams,
    session: SessionParams,
    limits: LimitParams | None = None,
    market_filter: MarketFilter | None = None,
    days: set[date] | None = None,
    cache: SignalCache | None = None,
) -> list[Trade]:
    """data: {symbol_id: {거래일: 1분봉}}. days 를 주면 그 날짜만 시뮬레이션한다.

    cache: 같은 data 로 조합만 바꿔 여러 번 돌릴 때 넘기면 신호 판단을 다시 계산하지 않는다.
    """
    limits = limits or LimitParams()
    trades: list[Trade] = []
    for sid, by_day in data.items():
        for d, bars in by_day.items():
            if days is not None and d not in days:
                continue
            trades.extend(
                simulate_day(sid, bars, det, ex, session, costs[sid], limits, market_filter,
                             cache)
            )
    return apply_day_limits(trades, limits, ex.stop_loss_rate)
