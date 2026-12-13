"""하루 단위 안전 한도와 설정 지문.

실시간 감시(realtime.scanner)와 백테스트(backtest.engine)가 같은 DayGuard 를 쓴다.
한도에 닿으면 그날 **새 진입만** 멈춘다. 이미 들고 있는 것은 규칙대로 판다.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, is_dataclass
from datetime import time
from typing import Any

DAILY_LOSS = "daily_loss"
CONSECUTIVE_LOSSES = "consecutive_losses"
API_ERRORS = "api_errors"
MARKET_DROP = "market_drop"

_EPS = 1e-12


@dataclass(frozen=True)
class GuardParams:
    """기본값은 모두 꺼짐이다 (설정 파일에서 읽어야 켜진다)."""

    # 하루 손실 한도 = 손절 한 번의 손실(손절폭 + 왕복 비용)의 이 배수. 0 = 끔
    loss_multiple: float = 0.0
    # 금액으로 정한 한도를 1회 주문 금액으로 나눈 값. 0 = 끔. 둘 다 있으면 작은 쪽을 쓴다.
    loss_cap_rate: float = 0.0
    cost_rate: float = 0.0               # 왕복 비용률 (수수료 2회 + 매도세)
    max_consecutive_losses: int = 0      # 연속으로 잃은 거래가 이 수면 그날은 쉰다. 0 = 끔
    api_error_limit: int = 0             # 연속 API 오류가 이 수면 새 진입을 잠시 쉰다. 0 = 끔
    api_error_pause_minutes: int = 10    # 마지막 오류 뒤 이만큼 지나야 다시 진입한다

    @classmethod
    def from_config(cls, risk_cfg: dict[str, Any] | None,
                    strategy_cfg: dict[str, Any] | None) -> GuardParams:
        r, s = risk_cfg or {}, strategy_cfg or {}
        cap, safety, costs = r.get("capital", {}), r.get("safety", {}), s.get("costs", {})
        amount = float(cap.get("max_order_amount_krw", 0) or 0)
        loss_krw = float(cap.get("max_daily_loss_krw", 0) or 0)
        return cls(
            loss_multiple=float(cap.get("max_daily_loss_multiple", 3) or 0),
            loss_cap_rate=loss_krw / amount if amount > 0 and loss_krw > 0 else 0.0,
            cost_rate=2 * float(costs.get("commission_rate", 0.00015))
            + float(costs.get("sell_tax_rate_stock", 0.0020)),
            max_consecutive_losses=int(safety.get("stop_on_consecutive_losses", 3) or 0),
            api_error_limit=(int(safety.get("api_error_limit", 5) or 0)
                             if safety.get("stop_on_api_error", True) else 0),
            api_error_pause_minutes=int(safety.get("api_error_pause_minutes", 10)),
        )

    def daily_loss_rate(self, stop_loss_rate: float) -> float | None:
        """그날 누적 순손실률(1회 주문 금액 대비)의 한도. 양수. 꺼져 있으면 None."""
        candidates = []
        if self.loss_multiple > 0:
            candidates.append(self.loss_multiple * (abs(stop_loss_rate) + self.cost_rate))
        if self.loss_cap_rate > 0:
            candidates.append(self.loss_cap_rate)
        return min(candidates) if candidates else None


class DayGuard:
    """하루치 상태. 끝난 거래를 record() 로 넣고, halted() 로 새 진입을 막을지 묻는다.

    한 번 닿으면 그날은 풀리지 않는다 (들고 있던 것이 이익으로 끝나도).
    """

    def __init__(self, params: GuardParams | None = None, stop_loss_rate: float = -0.005):
        self.params = params or GuardParams()
        self.limit = self.params.daily_loss_rate(stop_loss_rate)
        self.net_sum = 0.0       # 그날 끝난 거래의 순수익률 합 (음수 = 손실)
        self.streak = 0          # 연속으로 잃은 거래 수
        self.closed = 0
        self._halt: str | None = None

    def record(self, net_rate: float) -> None:
        self.closed += 1
        self.net_sum += net_rate
        self.streak = self.streak + 1 if net_rate <= 0 else 0
        if self._halt is None:
            if self.limit is not None and self.net_sum <= -self.limit + _EPS:
                self._halt = DAILY_LOSS
            elif 0 < self.params.max_consecutive_losses <= self.streak:
                self._halt = CONSECUTIVE_LOSSES

    def halted(self) -> str | None:
        return self._halt

    def usage(self) -> dict[str, Any]:
        """화면에 보여줄 사용률. loss_used: 손실 한도 중 쓴 비율(0~1), 한도가 없으면 None."""
        used = None
        if self.limit:
            used = min(1.0, max(0.0, -self.net_sum / self.limit))
        return {"halted": self._halt, "loss_used": used, "streak": self.streak,
                "streak_limit": self.params.max_consecutive_losses, "closed": self.closed}


def _plain(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return _plain(asdict(obj))
    if isinstance(obj, dict):
        return {str(k): _plain(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if isinstance(obj, time):
        return obj.isoformat()
    if isinstance(obj, float):
        return round(obj, 10)
    return obj


def fingerprint(*parts: Any) -> str:
    """거래를 고르고 손익을 정하는 설정들의 지문 (12자).

    신호·연습 매매·백테스트 기록에 함께 남긴다. 설정이 바뀌면 지문이 바뀌고, 서로 다른
    설정으로 한 거래가 한 판정에 섞이지 않게 된다.
    """
    text = json.dumps([_plain(p) for p in parts], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
