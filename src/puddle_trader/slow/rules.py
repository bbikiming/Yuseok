"""두 가지 규칙. 입력(종가들, 공포 지수)만 보고 판단하는 순수 함수다.

숫자는 docs/STRATEGY_REVIEW.md 의 시험에서 쓴 값이다. 바꾸면 시험한 적 없는 규칙이 된다.
closes 는 시간순(옛날 → 오늘)의 수정 종가이고, 마지막 값이 판단하는 날의 종가다.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

HOLD, CASH = "hold", "cash"
SIGNAL, NONE = "signal", "none"


@dataclass(frozen=True)
class TrendParams:
    sma_days: int = 200          # 이 거래일 수의 평균과 비교한다


@dataclass(frozen=True)
class PanicParams:
    lookback_days: int = 5       # '한 주'의 길이 (거래일)
    history_days: int = 252      # 비교하는 지난 기간 (약 1년)
    percentile: float = 0.02     # 지난 기간 중 하위 이 비율 안이면 '드물게 나쁜 한 주'
    vix_min: float = 30.0        # 그날 공포 지수가 이 이상이어야 신호
    hold_days: int = 5           # 산 뒤 이 거래일 수 뒤에 판다


@dataclass(frozen=True)
class TrendReading:
    state: str                   # HOLD(들고 있기) / CASH(현금으로 있기)
    close: float
    average: float

    @property
    def gap(self) -> float:
        """종가가 평균보다 얼마나 위(+)·아래(−)인가."""
        return self.close / self.average - 1


@dataclass(frozen=True)
class PanicReading:
    week_return: float           # 오늘까지 lookback_days 의 수익률
    cutoff: float                # 지난 기간 중 하위 percentile 의 경계값
    weak_week: bool              # week_return <= cutoff
    vix: float | None            # 그날의 공포 지수 (받지 못했으면 None)
    signal: bool                 # weak_week 이고 vix >= vix_min

    @property
    def state(self) -> str:
        return SIGNAL if self.signal else NONE


TREND_DEFAULT = TrendParams()
PANIC_DEFAULT = PanicParams()


def trend(closes: Sequence[float], p: TrendParams = TREND_DEFAULT) -> TrendReading | None:
    """종가가 최근 sma_days 평균보다 위면 들고 있기, 아니면 현금. 기록이 모자라면 None."""
    if len(closes) < p.sma_days:
        return None
    average = sum(closes[-p.sma_days:]) / p.sma_days
    return TrendReading(HOLD if closes[-1] > average else CASH, closes[-1], average)


def panic_week(closes: Sequence[float], vix: float | None,
               p: PanicParams = PANIC_DEFAULT) -> PanicReading | None:
    """드물게 크게 빠진 한 주이고 공포 지수가 높은가. 기록이 모자라면 None.

    비교 대상에는 오늘을 넣지 않는다 (지난 history_days 의 '한 주 수익률'들과 비교).
    공포 지수를 받지 못했으면 신호를 내지 않는다 (모르는 채로 사라고 하지 않는다).
    """
    look, n = p.lookback_days, len(closes)
    if n < look + p.history_days + 1:
        return None
    week = closes[-1] / closes[-1 - look] - 1
    past = sorted(closes[i] / closes[i - look] - 1 for i in range(n - 1 - p.history_days, n - 1))
    cutoff = past[int(len(past) * p.percentile)]
    weak = week <= cutoff
    return PanicReading(week, cutoff, weak, vix,
                        bool(weak and vix is not None and vix >= p.vix_min))
