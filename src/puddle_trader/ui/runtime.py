"""화면 뒤에서 도는 것들: 감시(연습 매매) 스레드, 백필·시험 작업, 데모 시나리오.

스레드 규칙: SQLite 연결은 그것을 쓰는 스레드 안에서 만든다. 화면 요청은 요청마다 새 연결을 연다.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .. import favorites, selection
from .. import notify as notify_mod
from ..api.client import TossApiError, TossClient
from ..api.endpoints import Account, MarketData, MarketInfo, StockInfo
from ..backtest import engine, verdict
from ..bars import from_api
from ..collect.backfill import backfill_many
from ..config import AppConfig, Credentials, credentials_present
from ..db import init_db
from ..db import repository as repo
from ..db.database import connect
from ..realtime.scanner import Scanner, SymbolSpec, load_day_state
from ..strategy.detector import DetectorParams
from . import service
from .access import lan_addresses, outside_url

DEMO_SYMBOLS = [("900001", "예시종목 A"), ("900002", "예시종목 B"), ("900003", "예시종목 C")]


def previous_close(md: MarketData, code: str, today: date) -> float | None:
    """전일 종가: 일봉 가운데 오늘보다 앞선 날짜의 마지막 봉 종가. 등락률의 기준이다.

    /prices 응답에는 현재가만 있어서 일봉(1d)에서 구한다. 응답에 오늘 봉이 들어 있든 아니든
    같은 결과가 나오도록, 날짜(한국 시간)로 걸러 낸다.
    """
    rows = (md.candles(code, "1d", 5) or {}).get("candles") or []
    earlier = [b for b in from_api(rows) if b.ts.astimezone(repo.KST).date() < today]
    return earlier[-1].close if earlier else None


class DemoScenario:
    """API 키 없이 화면을 써 볼 수 있는 가상 시나리오 (약 3분).

    A: 급락 후 반등 신호 → 연습 매수 → 가격이 올라 목표가에 팔림
    B: 같은 신호 → 연습 매수 → 가격이 내려 손절로 팔림
    C: 아무 일 없음
    """

    def __init__(self, start: datetime):
        self.a_buy = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
        self.b_buy = self.a_buy + timedelta(minutes=2)

    def anchor(self, symbol: str) -> datetime | None:
        """신호가 나는 분 경계. 이 시각 직전 봉이 '반등 봉'이다."""
        return {"900001": self.a_buy, "900002": self.b_buy}.get(symbol)

    def price(self, symbol: str, now: datetime) -> float:
        buy = self.anchor(symbol)
        if buy is None:
            return 100_000.0
        if now < buy:
            # 신호 전: 그 분의 봉 종가를 따라간다 (봉 이력과 현재가가 어긋나지 않게)
            from ..devtools.fake_server import PUDDLE_TAIL

            back = round((buy - timedelta(minutes=1)
                          - now.replace(second=0, microsecond=0)).total_seconds() / 60)
            return float(PUDDLE_TAIL[len(PUDDLE_TAIL) - 1 - back][3]) \
                if 0 <= back < len(PUDDLE_TAIL) else 100_000.0
        steps = int((now - buy - timedelta(seconds=5)).total_seconds() // 8)
        steps = min(max(steps, 0), 10 if symbol == "900001" else 7)
        return 99_300.0 + (100.0 if symbol == "900001" else -100.0) * steps


class Task:
    """백그라운드 작업 하나의 상태 (화면이 진행 상황을 물어본다)."""

    def __init__(self) -> None:
        self.state = "idle"        # idle / running / done / error
        self.message = ""
        self._lock = threading.Lock()

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return {"state": self.state, "message": self.message}

    def set(self, state: str | None = None, message: str | None = None) -> None:
        with self._lock:
            if state is not None:
                self.state = state
            if message is not None:
                self.message = message

    def start(self, fn) -> bool:
        with self._lock:
            if self.state == "running":
                return False
            self.state, self.message = "running", "시작하는 중…"

        def run() -> None:
            try:
                fn(self)
                if self.snapshot()["state"] == "running":
                    self.set("done")
            except Exception as exc:  # noqa: BLE001 - 작업 실패는 화면에 메시지로 보여준다
                self.set("error", str(exc))

        threading.Thread(target=run, daemon=True).start()
        return True


class UiApp:
    def __init__(self, demo: bool = False, state_dir: str | Path = "data",
                 demo_lead_seconds: float = 10.0):
        self.demo = demo
        self.demo_lead_seconds = demo_lead_seconds   # 데모 시작 후 첫 신호까지 걸리는 시간
        self.state_dir = Path(state_dir)
        cfg = AppConfig.load()
        default_db = cfg.app.get("database_path", "data/tradebot.sqlite")
        self.db_path = str(self.state_dir / "demo.sqlite") if demo else default_db
        if demo:
            Path(self.db_path).unlink(missing_ok=True)   # 데모는 매번 새로 시작
        init_db(self.db_path)
        self.state_path = self.state_dir / ("ui_state.demo.json" if demo else "ui_state.json")
        self.watch_task = Task()
        self.backfill_task = Task()
        self.backtest_task = Task()
        self.slow_task = Task()
        self._slow_retry_at: datetime | None = None    # 자동 점검을 못 했을 때 다시 해 볼 시각
        self.slow_now_fn = lambda: datetime.now(timezone.utc)   # 점검이 쓰는 시계
        self._stop = threading.Event()
        self._scanner: Scanner | None = None
        self._session_events: deque[dict[str, str]] = deque(maxlen=50)
        self._state_lock = threading.Lock()
        self._demo_server = None
        self._demo_clock = None
        self._md: MarketData | None = None
        self._client: TossClient | None = None
        self._prev_close: dict[str, float] = {}     # 종목 id → 전일 종가
        self._prev_day: date | None = None          # 위 값을 구한 날짜
        self._prev_loading = False
        self._prev_retry_at = 0.0
        self.notifier = notify_mod.Notifier()
        self.phone_port: int | None = None    # 휴대폰 접속을 켰을 때의 포트 (알림 링크에 쓴다)
        self.prev_close_pause = 0.2     # 일봉 조회 사이 쉬는 시간 (신호 조회를 막지 않게)
        self.now_fn = service.now_kst

    # ---- 저장되는 화면 상태 (연결 확인 결과, 마지막 판정) -------------------------
    def load_state(self) -> dict[str, Any]:
        with self._state_lock:
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}

    def update_state(self, **patch: Any) -> None:
        state = self.load_state()
        state.update(patch)
        with self._state_lock:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    def db(self):
        return connect(self.db_path)

    # ---- 증권사 연결 ------------------------------------------------------------
    def check_connection(self) -> dict[str, Any]:
        if self.demo:
            return {"ok": True, "message": "데모에서는 연결이 필요 없어요"}
        try:
            with TossClient(Credentials.from_env()) as client:
                accounts = Account(client).accounts()
            ok = bool(accounts)
            message = "연결됐어요" if ok else "연결은 됐지만 계좌가 없어요"
        except RuntimeError:
            ok, message = False, "토스증권 키가 아직 없어요"
        except TossApiError as exc:
            ok = False
            if exc.status in (400, 401):
                message = "키가 맞지 않아요. 다시 확인해 주세요"
            elif exc.code in ("network-error", "timeout"):
                message = "토스증권에 닿지 못했어요. 인터넷 연결을 확인하고 다시 눌러 주세요"
            else:
                message = f"연결하지 못했어요 ({exc.code})"
        self.update_state(auth={"ok": ok, "message": message,
                                "at": self.now_fn().isoformat(timespec="seconds")})
        return {"ok": ok, "message": message}

    # ---- 감시 (연습 매매) --------------------------------------------------------
    def start_watch(self) -> bool:
        self._stop.clear()
        return self.watch_task.start(self._run_watch)

    def stop_watch(self) -> None:
        self._stop.set()

    def _event(self, text: str) -> None:
        now = self.now_fn()
        self._session_events.appendleft({"at": now.isoformat(), "time": now.strftime("%H:%M"),
                                         "text": text})

    def _build_client(self) -> tuple[TossClient, list[SymbolSpec], Any]:
        cfg = AppConfig.load()
        if self.demo:
            from ..devtools.bench import VirtualClock
            from ..devtools.fake_server import FakeTossServer

            clock = VirtualClock()
            now = datetime.now(repo.KST)
            while now.weekday() >= 5:                 # 주말이면 직전 평일로
                now -= timedelta(days=1)
            start = (now.replace(hour=10, minute=21, second=0, microsecond=0)
                     - timedelta(seconds=self.demo_lead_seconds))
            clock.set(start)
            scenario = DemoScenario(start)
            server = FakeTossServer(latency_ms=30, now_fn=clock.now).start()
            server.price_fn, server.anchor_fn = scenario.price, scenario.anchor
            self._demo_server, self._demo_clock = server, clock
            self.now_fn = clock.now
            api = {"base_url": server.base_url, "token_cache_path": "",
                   "retry_backoff_seconds": 0.2}
            client = TossClient(Credentials("demo", "demo", 1), AppConfig(api=api))
            specs = [SymbolSpec("KR", code, name, "STOCK") for code, name in DEMO_SYMBOLS]
            return client, specs, clock.now
        client = TossClient(Credentials.from_env(), cfg)
        items = [x for x in favorites.load()["symbols"]
                 if x.get("enabled", True) and x.get("market") == "KR"]
        if not items:
            client.close()
            raise RuntimeError("지켜볼 국내 종목이 없어요. 관심종목을 먼저 추가해 주세요.")
        conn = self.db()
        known = {r["id"]: r["security_type"]
                 for r in conn.execute("SELECT id, security_type FROM symbols")}
        unknown = [str(x["code"]) for x in items
                   if not known.get(repo.symbol_id("KR", str(x["code"])))]
        if unknown:
            try:     # 종목 유형(주식/ETF)에 따라 세금·호가단위가 달라진다
                for info in StockInfo(client).stocks(unknown):
                    sid = repo.ensure_symbol(conn, "KR", info["symbol"], info.get("name"),
                                             info.get("securityType"))
                    known[sid] = info.get("securityType")
                conn.commit()
            except TossApiError:
                pass     # 조회 실패 시 주식으로 가정
        conn.close()
        specs = [SymbolSpec("KR", str(x["code"]), x.get("name") or None,
                            known.get(repo.symbol_id("KR", str(x["code"])))) for x in items]
        return client, specs, service.now_kst

    def _run_watch(self, task: Task) -> None:
        cfg = AppConfig.load()
        rt = cfg.strategy.get("realtime", {})
        try:
            client, specs, now_fn = self._build_client()
        except RuntimeError as exc:
            task.set("error", str(exc))
            return
        conn = self.db()
        md = MarketData(client)
        self._md = md
        self._client = client
        self._prev_day, self._prev_retry_at = None, 0.0   # 종목이 바뀌었을 수 있으니 다시 받는다
        scanner = Scanner(
            md, specs,
            DetectorParams.from_config(cfg.strategy),
            engine.ExitParams.from_config(cfg.strategy),
            engine.SessionParams.from_config(cfg.strategy),
            engine.LimitParams.from_config(cfg.risk, cfg.strategy),
            cfg.strategy.get("costs"), conn=conn, now_fn=now_fn,
            warnings_fn=StockInfo(client).warnings,
            calendar_fn=MarketInfo(client).calendar_kr,
            # 데모의 가상 시세에는 지수 대용 종목이 없다
            market_guard=(None if self.demo
                          else engine.MarketFilter.params_from_config(cfg.strategy)),
            order_amount=service.order_amount(cfg),
            config_hash=engine.config_fingerprint(cfg.strategy, cfg.risk),
            shadow_variants=engine.shadow_variants(cfg.strategy),
            shadow_hash=engine.detect_fingerprint(cfg.strategy),
            workers=int(rt.get("workers", 8)), prefilter=bool(rt.get("prefilter", True)),
            prefilter_ratio=float(rt.get("prefilter_ratio", 0.7)),
            max_spread_rate=float(rt.get("max_spread_rate", 0.004)),
            max_signal_age_seconds=float(rt.get("max_signal_age_seconds", 10.0)),
            settle_seconds=float(rt.get("settle_seconds", 1.0)),
            probe_interval_seconds=float(rt.get("probe_interval_seconds", 0.15)),
            near_poll_seconds=float(rt.get("poll_interval_near_seconds", 0.2)),
            near_barrier_rate=float(rt.get("near_barrier_rate", 0.002)),
            warm_connections=0 if self.demo else int(rt.get("warm_connections", 9)),
        )
        self._scanner = scanner
        task.set("running", f"종목 {len(specs)}개를 지켜보는 중")
        self._event(f"신호를 기다리기 시작했어요 (종목 {len(specs)}개)")

        by_id = {spec.id: spec for spec in specs}

        def on_event(kind: str, obj: Any) -> None:
            if kind == "error":
                task.set(message=f"증권사 응답이 불안정해요 ({getattr(obj, 'code', '오류')})")
                return
            if kind == "recovered":
                self._event("꺼져 있던 사이의 연습 매매: " + service.recovered_text(obj))
                return
            if kind == "halt":         # 스스로 멈췄다. 사람이 알아야 하므로 알림을 보낸다
                self._event(service.HALT_TEXT.get(obj, "새로 사는 것을 멈췄어요"))
                self.notifier.submit("alert", *service.halt_notice(obj))
                return
            if kind == "resume":
                self._event("다시 신호를 기다려요")
                return
            if kind == "close":        # 장이 끝났다. 하루에 한 번, 정해진 때에 정리해서 알린다
                self._event("오늘 장이 끝났어요")
                try:
                    self.notifier.submit(
                        "alert", *service.day_summary_notice(conn, AppConfig.load(), obj,
                                                             self.demo))
                except Exception:  # noqa: BLE001 - 알림 때문에 감시가 멈추면 안 된다
                    pass
                return
            task.set(message=f"종목 {len(specs)}개를 지켜보는 중")
            try:      # 알림은 뒤에서 나간다. 문구를 만들다 실패해도 감시는 계속한다
                links = self.signal_links(obj.signal_id)      # 알림을 누르면 이 신호 화면이 열린다
                if kind == "entry":
                    self.notifier.submit("entry", *service.entry_notice(cfg, obj, self.demo),
                                         links)
                elif kind == "exit" and obj.symbol_id in by_id:
                    spec = by_id[obj.symbol_id]
                    self.notifier.submit("exit", *service.exit_notice(cfg, spec, obj, self.demo),
                                         links)
            except Exception:  # noqa: BLE001 - 알림 때문에 연습 매매가 멈추면 안 된다
                pass

        try:
            scanner.run(
                self._stop, float(rt.get("poll_interval_seconds", 2.0)), on_event,
                float(rt.get("poll_interval_holding_seconds", 0.5)),
                float(rt.get("probe_start_seconds", 0.1)),
                0.0 if self.demo else float(rt.get("warm_lead_seconds", 2.0)),
            )
        finally:
            scanner.close()
            self._scanner = None
            self._md = None
            self._client = None
            conn.close()
            client.close()
            if self._demo_server is not None:
                self._demo_server.stop()
                self._demo_server = None
            self._event("지켜보기를 멈췄어요")
        task.set("idle", "")

    def live_positions(self) -> dict[str, float]:
        """보유 중인 종목의 최신 가격 (signal_id → 현재가)."""
        scanner = self._scanner
        if scanner is None:
            return {}
        out = {}
        for sid, pos in dict(scanner.positions).items():
            last = scanner.tape.last(sid)
            if last is not None:
                out[pos.signal_id] = last
        return out

    def _ensure_prev_closes(self) -> None:
        """감시 중이면 전일 종가를 하루에 한 번, 뒤에서 받아 둔다 (실패한 종목은 1분 뒤 다시)."""
        scanner, md = self._scanner, self._md
        today = self.now_fn().date()
        if (scanner is None or md is None or self._prev_loading or self._prev_day == today
                or time.monotonic() < self._prev_retry_at):
            return
        self._prev_loading = True
        specs = list(scanner.symbols)

        def work() -> None:
            closes: dict[str, float] = {}
            failed = False
            try:
                for i, spec in enumerate(specs):
                    if self._scanner is not scanner:      # 그사이 감시가 끝났다
                        return
                    if i:
                        time.sleep(self.prev_close_pause)
                    try:
                        value = previous_close(md, spec.code, today)
                    except (TossApiError, RuntimeError, ValueError, KeyError, TypeError):
                        value, failed = None, True
                    if value:
                        closes[spec.id] = value
                self._prev_close = closes
                if failed:
                    self._prev_retry_at = time.monotonic() + 60
                else:
                    self._prev_day = today
            finally:
                self._prev_loading = False

        threading.Thread(target=work, daemon=True).start()

    def signal_link(self, signal_id: str) -> str | None:
        """휴대폰에서 그 신호 화면을 여는 주소. 휴대폰 접속이 꺼져 있으면 열 수 없으므로 없다.

        같은 와이파이에서만 열린다. 접속 코드는 넣지 않는다 (알림은 바깥 서비스를 거치므로).
        """
        links = self.signal_links(signal_id)
        return links[0] if links else None

    def signal_links(self, signal_id: str) -> list[str]:
        """알림에 붙일 주소들. 바깥 주소(VPN)를 등록했으면 그것이 먼저, 집 와이파이 주소가 다음."""
        if self.phone_port is None:
            return []
        tail = f"/#/signal/{quote(signal_id, safe='')}"
        bases = [outside_url()] + [f"http://{ip}:{self.phone_port}" for ip in lan_addresses()[:1]]
        return [base + tail for base in bases if base]

    def watchlist(self) -> list[dict[str, Any]]:
        """옆 패널의 관심종목: 이름·코드·지켜보는지·최신 가격과 등락률(감시 중일 때만)·보유 여부."""
        self._ensure_prev_closes()
        if self.demo:
            items = [{"market": "KR", "code": code, "name": name, "enabled": True}
                     for code, name in DEMO_SYMBOLS]
        else:
            items = favorites.load()["symbols"]
        scanner = self._scanner
        held = set(dict(scanner.positions)) if scanner is not None else set()
        out = []
        for x in items:
            sid = repo.symbol_id(str(x.get("market", "KR")), str(x["code"]))
            last = scanner.tape.last(sid) if scanner is not None else None
            prev = self._prev_close.get(sid) if scanner is not None else None
            out.append({
                "symbol_id": sid, "market": x.get("market", "KR"), "code": str(x["code"]),
                "name": x.get("name") or str(x["code"]),
                "enabled": x.get("enabled", True) is not False,
                "last": last, "prev_close": prev,
                "change_rate": (last / prev - 1) if last is not None and prev else None,
                "holding": sid in held,
            })
        return out

    def in_session(self) -> bool:
        cfg = AppConfig.load()
        ses = engine.SessionParams.from_config(cfg.strategy)
        now = self.now_fn()
        open_ = datetime.combine(now.date(), ses.open, tzinfo=now.tzinfo)
        close = datetime.combine(now.date(), ses.close, tzinfo=now.tzinfo)
        return now.weekday() < 5 and open_ <= now < close and not self.holiday()

    def favorites_checked(self, cfg: AppConfig) -> list[dict[str, Any]]:
        """관심종목과, 각 종목이 이 규칙에 맞는지 점검한 결과 (selection.check)."""
        symbols = [dict(s) for s in favorites.load()["symbols"]]
        scanner = self._scanner
        prices = {}
        if scanner is not None:
            for s in symbols:
                sid = repo.symbol_id(str(s.get("market", "KR")), str(s["code"]))
                if (last := scanner.tape.last(sid)) is not None:
                    prices[sid] = last
        conn = self.db()
        try:
            checks = selection.check_symbols(conn, symbols, service.order_amount(cfg), prices)
        finally:
            conn.close()
        for s, c in zip(symbols, checks, strict=True):
            s["check"] = c
        return symbols

    def quote_age(self) -> float | None:
        """마지막으로 가격을 확인한 지 몇 초 지났는가. 감시 중이 아니거나 아직 없으면 None."""
        scanner = self._scanner
        if scanner is None or scanner.last_quote_at is None:
            return None
        return max(0.0, (self.now_fn() - scanner.last_quote_at).total_seconds())

    def throttled(self) -> bool:
        """증권사가 요청이 너무 잦다고 해서(429) 지금 스스로 속도를 낮춘 상태인가."""
        client = self._client
        if client is None:
            return False
        return any(s["rate"] < s["configured"] for s in client.throttle_state().values())

    def holiday(self) -> bool:
        """오늘이 휴장일로 확인됐는가 (감시 중일 때만 안다)."""
        scanner = self._scanner
        return scanner is not None and scanner.holiday(self.now_fn().date())

    def guard_usage(self, conn, cfg: AppConfig) -> dict[str, Any]:
        """오늘 안전 한도를 얼마나 썼는지. 감시 중이 아니면 연습 매매 기록에서 계산한다."""
        now = self.now_fn()
        scanner = self._scanner
        if scanner is not None:
            return scanner.guard_status(now)
        limits = engine.LimitParams.from_config(cfg.risk, cfg.strategy)
        sl = engine.ExitParams.from_config(cfg.strategy).stop_loss_rate
        return load_day_state(conn, now.date(), limits, sl).guard.usage()

    def session_events(self) -> list[dict[str, str]]:
        return list(self._session_events)

    # ---- 과거 기록 받기 ----------------------------------------------------------
    def start_backfill(self) -> bool:
        def work(task: Task) -> None:
            targets = [(x["market"], str(x["code"]), x.get("name"))
                       for x in favorites.load()["symbols"] if x.get("enabled", True)]
            if not targets:
                raise RuntimeError("관심종목이 없어요. 먼저 종목을 추가해 주세요.")
            try:
                creds = Credentials.from_env()
            except RuntimeError:
                raise RuntimeError("토스증권 키가 없어요. 설정에서 먼저 연결해 주세요.") from None
            conn = self.db()
            done = 0

            def report(item) -> None:
                nonlocal done
                done += 1
                task.set(message=f"{done} / {len(targets)} 종목 받는 중…")

            try:
                with TossClient(creds) as client:
                    results = backfill_many(client, conn, targets, "1m", on_result=report)
            finally:
                conn.close()
            failed = [r for r in results if isinstance(r, tuple)]
            if failed and len(failed) == len(results):
                raise RuntimeError(f"기록을 받지 못했어요 ({failed[0][1]})")
            task.set("done", f"{len(results) - len(failed)}개 종목의 기록을 받았어요"
                     + (f" (실패 {len(failed)}개)" if failed else ""))

        return self.backfill_task.start(work)

    # ---- 과거로 시험 -------------------------------------------------------------
    def start_backtest(self) -> bool:
        def work(task: Task) -> None:
            task.set(message="지난 기록에 규칙을 대 보는 중…")
            conn = self.db()
            try:
                result = run_verdict(conn, AppConfig.load())
            finally:
                conn.close()
            result["at"] = self.now_fn().isoformat(timespec="seconds")
            self.update_state(backtest=result)
            task.set("done", "시험이 끝났어요")

        return self.backtest_task.start(work)

    # ---- 하루 한 번 점검 ("천천히") ----------------------------------------------
    SLOW_RETRY_MINUTES = 30

    def start_slow_check(self, auto_now: datetime | None = None) -> bool:
        """일별 가격을 받아 두 규칙을 점검하고, 할 일이 생기면 알린다. 주문은 넣지 않는다.

        auto_now: 정해 둔 시각의 자동 점검이면 그때의 한국 시각. 점검이 끝까지 됐을 때만
        '오늘은 했다'고 적는다. 못 했으면 조금 뒤에 다시 하고, 그날 처음 한 번은 알린다.
        """
        from ..config import today_kst
        from ..slow import prices, runner
        from ..slow.settings import SlowConfig

        def work(task: Task) -> None:
            cfg = SlowConfig.load()
            task.set(message="일별 가격을 받는 중…")
            try:
                conn = self.db()
                try:
                    out = runner.run(conn, cfg, prices.default_source(cfg.source),
                                     self.slow_now_fn(), today_kst())
                finally:
                    conn.close()
            except Exception as exc:
                self._slow_auto_failed(auto_now, f"점검하다가 문제가 생겼어요 ({exc})")
                raise
            if not out.result.ok:
                reason = runner.lines(out, cfg)[0]
                task.set("error", reason)
                self._slow_auto_failed(auto_now, reason)
                return
            for title, body in out.notices:
                self.notifier.submit("alert", title, body)
            n = len(out.new_tasks)
            done = (f"점검했어요. 새로 생긴 할 일 {n}개" if n
                    else "점검했어요. 새로 생긴 할 일은 없어요")
            if out.result.incomplete:
                why = "; ".join(note for r in out.result.pairs for note in r.notes)
                task.set("done", done + ". 다만 최신 값이 아직 다 들어오지 않았어요. 조금 뒤에 "
                                        "다시 점검해 주세요")
                self._slow_auto_failed(auto_now, why)
                return
            if auto_now is not None:
                self._slow_retry_at = None
                self.update_state(slow_auto_day=auto_now.date().isoformat())
            task.set("done", done)

        return self.slow_task.start(work)

    def _slow_auto_failed(self, auto_now: datetime | None, reason: str) -> None:
        """자동 점검을 끝까지 못 했다. 조금 뒤에 다시 하고, 그날 처음 한 번만 알린다."""
        if auto_now is None:
            return
        self._slow_retry_at = auto_now + timedelta(minutes=self.SLOW_RETRY_MINUTES)
        day = auto_now.date().isoformat()
        if self.load_state().get("slow_auto_fail_day") == day:
            return
        self.update_state(slow_auto_fail_day=day)
        self.notifier.submit(
            "alert", "[확인 필요] 오늘 자동 점검을 끝내지 못했어요",
            f"{reason[:300]} {self.SLOW_RETRY_MINUTES}분마다 다시 해 봅니다. 되면 따로 알리지 "
            "않고, 할 일이 있을 때만 알려요. 점검이 되기 전에는 오늘의 판단이 없습니다.")

    def slow_due(self, now: datetime | None = None) -> bool:
        """정해 둔 시각이 지났고 오늘 아직 스스로 점검을 끝내지 않았는가 (한국 시간 기준)."""
        from ..config import _KST
        from ..slow.settings import SlowConfig

        now = (now or datetime.now(_KST)).astimezone(_KST)
        cfg = SlowConfig.load()
        if self.demo or not cfg.pairs or cfg.check_time is None:
            return False
        if now.time() < cfg.check_time:
            return False
        if self.load_state().get("slow_auto_day") == now.date().isoformat():
            return False
        retry_at = self._slow_retry_at
        return retry_at is None or now >= retry_at or now.date() != retry_at.date()

    def slow_tick(self, now: datetime | None = None) -> bool:
        """자동 점검을 할 때가 됐으면 시작한다. 켜져 있지 않던 날은 다음에 켤 때 따라잡는다."""
        from ..config import _KST

        if not self.slow_due(now):
            return False
        return self.start_slow_check((now or datetime.now(_KST)).astimezone(_KST))

    def start_slow_schedule(self, every_seconds: float = 60.0) -> None:
        """화면이 켜져 있는 동안 1분마다 자동 점검할 때인지 본다."""
        def loop() -> None:
            while not self._stop.wait(every_seconds):
                try:
                    self.slow_tick()
                except Exception:  # noqa: BLE001 - 자동 점검이 화면을 멈추면 안 된다
                    pass

        self.slow_tick()
        threading.Thread(target=loop, daemon=True).start()

    def shutdown(self) -> None:
        self._stop.set()


def run_verdict(conn, cfg: AppConfig) -> dict[str, Any]:
    """지난 기록으로 시험해 통과 / 통과 못 함 / 판정 보류를 정한다 (backtest.verdict)."""
    return verdict.evaluate(conn, cfg.strategy, cfg.risk, service.NEED_DAYS)


def has_keys() -> bool:
    return credentials_present()
