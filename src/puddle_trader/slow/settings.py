"""config/slow.yaml 읽기."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time
from typing import Any

from .. import config as config_mod
from ..risk import fingerprint
from .rules import PanicParams, TrendParams


@dataclass(frozen=True)
class Pair:
    name: str
    signal: str           # 판단용 종목
    hold: str             # 추세 신호 때 드는 종목
    leverage: int = 1
    panic_hold: str = ""  # 공포 주간 신호 때 사는 종목 (비우면 signal 과 같다)

    @property
    def panic_symbol(self) -> str:
        return self.panic_hold or self.signal


@dataclass(frozen=True)
class SlowConfig:
    pairs: tuple[Pair, ...] = ()
    fear_index: str = "^VIX"
    rate_index: str = "^IRX"
    trend: TrendParams = field(default_factory=TrendParams)
    panic: PanicParams = field(default_factory=PanicParams)
    switch_cost: float = 0.0015
    expense: float = 0.0095
    trend_published: date | None = None
    source: str = "yahoo"
    check_time: time | None = time(7, 30)   # 화면이 켜져 있으면 이 시각(한국 시간) 뒤에 스스로 점검
    calendar: str = "us"                    # 거래일 달력 (us 가 아니면 평일만 따진다)
    extra_pairs: tuple[str, ...] = ()       # 설정에 적혔지만 쓰지 않는 짝의 이름 (하나만 쓴다)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> SlowConfig:
        raw = raw or {}
        rules = raw.get("rules") or {}
        hist = raw.get("history") or {}
        t, p = rules.get("trend") or {}, rules.get("panic_week") or {}
        pairs = tuple(
            Pair(name=str(x["name"]), signal=str(x["signal"]), hold=str(x["hold"]),
                 leverage=int(x.get("leverage", 1)), panic_hold=str(x.get("panic_hold") or ""))
            for x in raw.get("pairs") or [])
        published = hist.get("trend_published")
        # 크기(약속)가 하나라서 짝도 하나만 쓴다. 둘을 쓰면 같은 금액을 두 번 사라고 하게 된다.
        return cls(
            pairs=pairs[:1],
            extra_pairs=tuple(p.name for p in pairs[1:]),
            fear_index=str(raw.get("fear_index", "^VIX")),
            rate_index=str(raw.get("rate_index", "^IRX")),
            trend=TrendParams(sma_days=int(t.get("sma_days", 200))),
            panic=PanicParams(
                lookback_days=int(p.get("lookback_days", 5)),
                history_days=int(p.get("history_days", 252)),
                percentile=float(p.get("percentile", 0.02)),
                vix_min=float(p.get("vix_min", 30)),
                hold_days=int(p.get("hold_days", 5))),
            switch_cost=float(hist.get("switch_cost", 0.0015)),
            expense=float(hist.get("expense", 0.0095)),
            trend_published=date.fromisoformat(str(published)) if published else None,
            source=str(raw.get("source", "yahoo")),
            check_time=(time.fromisoformat(str(raw["check_time"]))
                        if raw.get("check_time") else None),
            calendar=str(raw.get("calendar", "us")),
        )

    @classmethod
    def load(cls) -> SlowConfig:
        return cls.from_dict(config_mod._load_yaml("slow.yaml"))

    def symbols(self) -> list[str]:
        """점검에 필요한 종목 전부 (중복 없이, 순서 유지)."""
        out: list[str] = []
        for pair in self.pairs:
            for s in (pair.signal, pair.hold, pair.panic_symbol):
                if s not in out:
                    out.append(s)
        for s in (self.fear_index, self.rate_index):
            if s and s not in out:
                out.append(s)
        return out

    def rules_hash(self, pair: Pair) -> str:
        """규칙 숫자와 판단에 쓰는 종목의 지문.

        규칙이 바뀌거나, 같은 이름의 짝에서 판단용 종목·공포 지수를 바꾸면 그 전의 신호
        기록과 섞이지 않게 한다.
        """
        return fingerprint(self.trend, self.panic, pair.signal, self.fear_index)
