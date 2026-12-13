"""tradebot CLI 진입점.

구현: init / auth test / favorites / backfill / data status / backtest /
      watch(paper) / bench / latency / ui(브라우저 화면).
스텁: 학습 루프 명령. 실주문 명령은 아직 없다 (기본 모드는 paper).
"""
from __future__ import annotations

from pathlib import Path

import typer

from . import favorites as favorites_store
from .config import AppConfig, Credentials
from .db import init_db

app = typer.Typer(help="Puddle Trader CLI — 토스증권 웅덩이 단타 보조 시스템")
favorites_app = typer.Typer(help="관심종목 관리")
auth_app = typer.Typer(help="인증")
slow_app = typer.Typer(help="하루 한 번 점검 ('천천히'). 알려 주기만 하고 주문은 넣지 않는다")
app.add_typer(favorites_app, name="favorites")
app.add_typer(auth_app, name="auth")
app.add_typer(slow_app, name="slow")



@app.command()
def init() -> None:
    """기본 디렉토리와 SQLite DB 를 생성한다."""
    cfg = AppConfig.load()
    for d in ("config", "data", "logs", "reports", "models", "exports"):
        Path(d).mkdir(exist_ok=True)
    db_path = cfg.app.get("database_path", "data/tradebot.sqlite")
    init_db(db_path)
    typer.echo(f"[INIT] 디렉토리 생성 완료, DB: {db_path}")


@auth_app.command("test")
def auth_test() -> None:
    """토큰 발급과 계좌 조회 가능 여부를 확인한다."""
    from .api import TossClient
    from .api.endpoints import Account

    try:
        with TossClient(Credentials.from_env()) as client:
            accounts = Account(client).accounts()
            typer.echo("[AUTH] Access token issued successfully")
            typer.echo(f"[ACCOUNT] {len(accounts)} account(s) found")
            typer.echo("[STATUS] Ready")
    except Exception as exc:  # noqa: BLE001
        typer.echo(f"[ERROR] {exc}")
        raise typer.Exit(code=1) from None


def _load_favorites() -> dict:
    return favorites_store.load()


def _save_favorites(data: dict) -> None:
    favorites_store.save(data)


@favorites_app.command("add")
def favorites_add(symbol: str, name: str = typer.Option("", "--name")) -> None:
    """관심종목 추가. SYMBOL 형식: KR:000660 또는 US:NVDA"""
    market, _, code = symbol.partition(":")
    if not code:
        typer.echo("형식 오류: KR:000660 처럼 입력하세요.")
        raise typer.Exit(code=1)
    data = _load_favorites()
    if any(s["code"] == code and s["market"] == market for s in data["symbols"]):
        typer.echo("이미 등록된 종목입니다.")
        raise typer.Exit()
    data["symbols"].append({"market": market, "code": code, "name": name, "enabled": True})
    _save_favorites(data)
    typer.echo(f"[ADD] {market}:{code} {name}")


@favorites_app.command("list")
def favorites_list() -> None:
    """관심종목과, 각 종목이 이 규칙에 맞는지 점검한 결과 (받아 둔 분봉이 있을 때)."""
    from . import selection

    symbols = _load_favorites()["symbols"]
    checks = [selection.check(market=str(s.get("market", "KR")), name=s.get("name"), price=None)
              for s in symbols]                      # 받아 둔 기록이 없으면 이름만 본다
    if Path(_db_path()).exists():
        cfg = AppConfig.load()
        amount = float(cfg.risk.get("capital", {}).get("max_order_amount_krw", 0) or 0)
        conn = _open_db()
        checks = selection.check_symbols(conn, symbols, amount)
        conn.close()
    for s, c in zip(symbols, checks, strict=True):
        flag = "on" if s.get("enabled", True) else "off"
        tick = f" · 한 칸 {c['tick_rate'] * 100:.2f}%" if c.get("tick_rate") else ""
        typer.echo(f"[{flag}] {s['market']}:{s['code']} {s.get('name', '')}{tick}")
        for note in c["notes"]:
            typer.echo(f"      [확인] {note}")


@favorites_app.command("remove")
def favorites_remove(symbol: str) -> None:
    market, _, code = symbol.partition(":")
    data = _load_favorites()
    before = len(data["symbols"])
    data["symbols"] = [
        s for s in data["symbols"] if not (s["code"] == code and s["market"] == market)
    ]
    _save_favorites(data)
    typer.echo(f"[REMOVE] {before - len(data['symbols'])} 종목 삭제")


@app.command()
def watch(
    mode: str = typer.Option("paper", "--mode", help="현재 paper 만 지원"),
    duration: float = typer.Option(0, "--duration", help="N초 뒤 종료 (0 = 장 마감/Ctrl-C 까지)"),
) -> None:
    """장중 감시: 가격 폴링 → 분 마감 탐지 → 가상 진입/청산. 실주문은 하지 않는다."""
    import signal as _signal
    import threading
    from datetime import datetime

    from .api import TossApiError, TossClient
    from .api.endpoints import MarketData, MarketInfo, StockInfo
    from .backtest import engine
    from .db import repository as repo
    from .realtime.scanner import Scanner, SymbolSpec
    from .strategy.detector import DetectorParams

    if mode != "paper":
        typer.echo("현재는 paper 모드만 지원합니다 (실주문 미구현).")
        raise typer.Exit(code=1)
    cfg = AppConfig.load()
    rt = cfg.strategy.get("realtime", {})
    favorites = [x for x in _load_favorites()["symbols"]
                 if x.get("enabled", True) and x["market"] == "KR"]
    if not favorites:
        typer.echo("KR 관심종목이 없습니다. `tradebot favorites add KR:000660` 로 등록하세요.")
        raise typer.Exit(code=1)
    conn = _open_db()
    rows = conn.execute("SELECT id, security_type FROM symbols")
    known = {r["id"]: r["security_type"] for r in rows}
    specs = [
        SymbolSpec(x["market"], x["code"], x.get("name"),
                   known.get(repo.symbol_id(x["market"], x["code"])))
        for x in favorites
    ]
    unknown = [sp.code for sp in specs if not sp.security_type]
    stop = threading.Event()
    _signal.signal(_signal.SIGINT, lambda *_: stop.set())

    from .notify import Notifier
    from .ui import service as ui_service

    notifier = Notifier()       # .env 에 알림을 설정해 두었을 때만 실제로 보낸다

    def on_event(kind, obj):
        ts = datetime.now(repo.KST).strftime("%H:%M:%S")
        if kind == "entry":
            typer.echo(f"[{ts}] PAPER BUY {obj.spec.id} {obj.entry_price:,.0f} "
                       f"TP {obj.tp:,.0f} SL {obj.sl:,.0f}")
            notifier.submit("entry", *ui_service.entry_notice(cfg, obj))
        elif kind == "halt":
            typer.echo(f"[{ts}] 새 진입 중단: {ui_service.HALT_TEXT.get(obj, obj)}")
            notifier.submit("alert", *ui_service.halt_notice(obj))
        elif kind == "resume":
            typer.echo(f"[{ts}] 새 진입 재개")
        elif kind == "recovered":
            typer.echo(f"[{ts}] 꺼져 있던 사이의 연습 매매 정리: {ui_service.recovered_text(obj)}")
        elif kind == "exit":
            typer.echo(f"[{ts}] PAPER SELL {obj.symbol_id} {obj.exit_price:,.0f} "
                       f"{obj.result} 순수익 {obj.net_rate:+.3%}")
            spec = next((sp for sp in specs if sp.id == obj.symbol_id), None)
            if spec is not None:
                notifier.submit("exit", *ui_service.exit_notice(cfg, spec, obj))
        else:
            typer.echo(f"[{ts}] API 오류: {obj}")

    try:
        with TossClient(Credentials.from_env()) as client:
            if unknown:
                # 종목 유형을 모르면 비용 모델(거래세·호가단위)이 틀린다. 한 번 조회해 저장한다.
                try:
                    for info in StockInfo(client).stocks(unknown):
                        repo.ensure_symbol(conn, "KR", info["symbol"], info.get("name"),
                                           info.get("securityType"))
                        specs = [
                            SymbolSpec(sp.market, sp.code, sp.name, info.get("securityType"))
                            if sp.code == info["symbol"] else sp for sp in specs
                        ]
                    conn.commit()
                except TossApiError as exc:
                    typer.echo(f"[WARN] 종목 유형 조회 실패 — 주식으로 가정: {exc}")
            try:
                today = MarketInfo(client).calendar_kr().get("today", {})
                if today.get("integrated") is None:
                    typer.echo("[WATCH] 오늘은 휴장일입니다.")
                    raise typer.Exit()
            except TossApiError:
                pass      # 캘린더 조회 실패 시 시간 기준으로만 판단
            scanner = Scanner(
                MarketData(client), specs,
                DetectorParams.from_config(cfg.strategy),
                engine.ExitParams.from_config(cfg.strategy),
                engine.SessionParams.from_config(cfg.strategy),
                engine.LimitParams.from_config(cfg.risk, cfg.strategy),
                cfg.strategy.get("costs"), conn=conn,
                warnings_fn=StockInfo(client).warnings,
                calendar_fn=MarketInfo(client).calendar_kr,
                market_guard=engine.MarketFilter.params_from_config(cfg.strategy),
                order_amount=ui_service.order_amount(cfg),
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
                warm_connections=int(rt.get("warm_connections", 9)),
            )
            typer.echo(f"[WATCH] paper 모드, 종목 {len(specs)}개. Ctrl-C 로 종료.")
            if not scanner.in_session(datetime.now(repo.KST)):
                typer.echo("  지금은 거래 시간이 아닙니다. 장이 열리면 자동으로 시작합니다.")
            if duration > 0:
                threading.Timer(duration, stop.set).start()
            scanner.run(
                stop, float(rt.get("poll_interval_seconds", 2.0)), on_event,
                float(rt.get("poll_interval_holding_seconds", 0.5)),
                float(rt.get("probe_start_seconds", 0.1)),
                float(rt.get("warm_lead_seconds", 2.0)),
            )
            scanner.close()
            typer.echo("[WATCH] 종료. 지연 통계:")
            typer.echo(scanner.stats.format() or "  (측정값 없음)")
            if scanner.closed:
                nets = [t.net_rate for t in scanner.closed]
                typer.echo(f"  가상 거래 {len(nets)}회, 평균 순수익 {sum(nets) / len(nets):+.3%}")
    except RuntimeError as exc:
        typer.echo(f"[ERROR] {exc}")
        raise typer.Exit(code=1) from None
    finally:
        conn.close()


@app.command()
def ui(
    port: int = typer.Option(8765, "--port"),
    demo: bool = typer.Option(False, "--demo", help="API 키 없이 가상 데이터로 화면을 써 본다"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="브라우저 자동 열기"),
    phone: bool = typer.Option(
        False, "--phone", help="같은 와이파이의 휴대폰에서도 열 수 있게 한다 (접속 코드 필요)"),
) -> None:
    """브라우저로 여는 화면을 띄운다 (기본은 이 컴퓨터에서만 접속 가능, 실주문 없음)."""
    import sys
    import webbrowser

    from .ui import qr
    from .ui.access import lan_addresses
    from .ui.runtime import UiApp
    from .ui.server import serve

    for d in ("data", "logs", "reports", "models", "exports"):
        Path(d).mkdir(exist_ok=True)
    ui_app = UiApp(demo=demo)
    url = f"http://127.0.0.1:{port}"
    typer.echo(f"[UI] {url} 에서 화면을 엽니다. 끝내려면 Ctrl-C.")
    if demo:
        typer.echo("[UI] 데모: 가상 데이터로 약 3분짜리 시나리오를 보여줍니다. "
                   "실제 주문은 없고 키도 필요 없어요.")
        ui_app.start_watch()
    ui_app.start_slow_schedule()     # "천천히": 정해 둔 시각이 지나면 하루 한 번 스스로 점검
    if open_browser:
        webbrowser.open(url)
    def announce(access) -> None:
        if not phone:
            return
        ips = lan_addresses()
        typer.echo("[UI] 휴대폰 접속을 켰습니다. 휴대폰을 이 컴퓨터와 같은 와이파이에 연결한 뒤:")
        for ip in ips:
            typer.echo(f"       주소  http://{ip}:{port}")
        if not ips:
            typer.echo("       (이 컴퓨터의 내부 주소를 찾지 못했어요. 네트워크 설정에서 IP 를 "
                       f"확인해 http://<IP>:{port} 로 여세요)")
        typer.echo(f"       접속 코드  {access.code[:3]} {access.code[3:]}")
        if ips and sys.stdout.isatty():     # 휴대폰 카메라로 찍으면 주소와 코드가 한 번에 들어간다
            typer.echo("       또는 아래 QR 코드를 휴대폰 카메라로 찍으세요:")
            typer.echo(qr.to_terminal(qr.matrix(f"http://{ips[0]}:{port}/?code={access.code}")))
        typer.echo("[UI] 통신이 암호화되지 않습니다. 집처럼 믿을 수 있는 와이파이에서만 쓰고, "
                   "카페·공용 와이파이에서는 켜지 마세요.")

    try:
        serve(ui_app, port, phone=phone, on_start=announce)
    except KeyboardInterrupt:
        typer.echo("\n[UI] 종료합니다.")
    except OSError as exc:
        typer.echo(f"[ERROR] {port}번 포트를 열 수 없어요: {exc}. --port 로 다른 번호를 써 보세요.")
        raise typer.Exit(code=1) from None


@app.command()
def compare(
    day: str = typer.Option("", "--date", help="YYYY-MM-DD (기본: 오늘)"),
) -> None:
    """실시간 감시가 낸 신호를 그날의 확정된 1분봉으로 다시 계산한 신호와 대조한다.

    장이 끝난 뒤 `tradebot backfill` 로 그날 분봉을 받은 다음 실행한다.
    """
    from datetime import date as _date
    from datetime import datetime

    from .backtest.compare import compare_day
    from .db import repository as repo

    cfg = AppConfig.load()
    target = _date.fromisoformat(day) if day else datetime.now(repo.KST).date()
    conn = _open_db()
    res = compare_day(conn, cfg.strategy, target)
    conn.close()
    pct = lambda x: "—" if x is None else f"{x:.0%}"  # noqa: E731
    typer.echo(f"[COMPARE] {res['day']} · 분봉이 있는 종목 {res['symbols']}개")
    if res["no_bars"]:
        typer.echo(f"  분봉이 없어 대조하지 못한 종목: {', '.join(res['no_bars'])} "
                   "(`tradebot backfill` 먼저)")
    typer.echo(f"  실시간 신호 {res['live_signals']}건 · 확정 봉으로 계산한 신호 "
               f"{res['backtest_signals']}건")
    typer.echo(f"  실시간 신호가 확정 봉으로도 신호인 비율: {pct(res['precision'])} "
               f"(어긋난 것 {len(res['only_live'])}건)")
    typer.echo(f"  그날의 첫 신호를 실시간도 낸 비율: {pct(res['recall'])} "
               f"(놓친 것 {len(res['missed'])}건 / {res['first_signals']}건)")
    if res["entry_gap"] is not None:
        typer.echo(f"  진입가 차이(실시간 − 백테스트 가정): {res['entry_gap']:+.3%} "
                   f"({res['entries_compared']}건 평균). 양수면 비용 가정을 올려야 한다.")
    for row in res["only_live"][:10]:
        typer.echo(f"    확정 봉으로는 신호가 아님: {row['symbol_id']} {row['at']}")
    for row in res["missed"][:10]:
        typer.echo(f"    실시간이 놓침: {row['symbol_id']} {row['at']}")
    if res["precision"] is not None and res["precision"] < 0.95:
        typer.echo("  [확인 필요] 실시간이 본 봉과 과거 기록이 다릅니다. "
                   "`tradebot latency --candle-lag` 로 분봉 확정 시점을 확인하세요.")


@app.command()
def bench(
    symbols: int = typer.Option(20, "--symbols"),
    signals: int = typer.Option(1, "--signals", help="동시에 신호가 나는 종목 수"),
    latency_ms: float = typer.Option(150, "--latency-ms", help="가짜 서버 응답 지연"),
    jitter_ms: float = typer.Option(0, "--jitter-ms"),
    server_limit: float = typer.Option(0, "--server-limit", help="서버 초당 한도 (0 = 없음)"),
    connect_ms: float = typer.Option(0, "--connect-ms", help="새 연결 수립 지연 (TLS 흉내)"),
    new_bar_delay_ms: float = typer.Option(
        0, "--new-bar-delay-ms", help="분이 바뀐 뒤 새 봉이 보이기까지의 지연"
    ),
    cycles: int = typer.Option(10, "--cycles"),
) -> None:
    """가짜 서버로 분 마감 처리 지연을 잰다 (API 키 불필요)."""
    from .devtools import bench as b

    cases = list(b.DEFAULT_CASES)
    if connect_ms:
        cases.append(b.BenchCase("병렬 8 + 후보 압축 + 사전 연결", workers=8, prefilter=True,
                                 warm=True))
        cases.append(b.BenchCase("위 + 안전 확인", workers=8, prefilter=True, warm=True,
                                 safety=True))
    if server_limit:
        cases = [b.BenchCase(c.label + ", 제한기", c.workers, c.prefilter,
                             max(1.0, server_limit * 0.8), c.warm, c.safety) for c in cases]
    typer.echo(f"종목 {symbols}, 신호 {signals}, 응답 지연 {latency_ms:.0f}ms"
               f"(+0~{jitter_ms:.0f}), 연결 수립 {connect_ms:.0f}ms, "
               f"서버 한도 {server_limit or '없음'}, {cycles}사이클")
    # 연결 수립 지연을 볼 때는 사이클 사이에 연결이 닫히도록 쉰다 (실운용의 60초 간격 흉내).
    idle = {"idle_seconds": 1.3, "keepalive_seconds": 1.0} if connect_ms else {}
    results = [
        b.run_case(c, n_symbols=symbols, n_signals=signals, latency_ms=latency_ms,
                   jitter_ms=jitter_ms, server_limit=server_limit or None,
                   connect_ms=connect_ms, new_bar_delay_ms=new_bar_delay_ms, cycles=cycles,
                   **idle)
        for c in cases
    ]
    typer.echo(b.format_results(results))
    typer.echo("결정 = 분이 바뀐 순간부터 진입 결정까지 (직전 봉 확정 대기 포함). "
               "실제 값은 `tradebot latency` 로 잰 토스 서버 응답 시간에 따라 달라진다.")


@app.command()
def latency(
    samples: int = typer.Option(10, "--samples"),
    candle_lag: bool = typer.Option(False, "--candle-lag", help="분봉 반영 지연 측정 (장중에만)"),
) -> None:
    """실제 토스 API 의 응답 시간·한도 헤더·시계 오차를 잰다."""
    from .api import TossClient
    from .devtools import probe

    cfg = AppConfig.load()
    favorites = [x for x in _load_favorites()["symbols"] if x.get("enabled", True)]
    codes = [x["code"] for x in favorites if x["market"] == "KR"]
    if not codes:
        typer.echo("KR 관심종목이 없습니다.")
        raise typer.Exit(code=1)
    try:
        with TossClient(Credentials.from_env()) as client:
            res = probe.measure_endpoints(client, codes, samples)
            typer.echo("[LATENCY] 엔드포인트 응답 시간")
            for name, m in res.items():
                typer.echo(f"  {name:<24} p50 {m['p50']:>6.0f}ms  p95 {m['p95']:>6.0f}ms  "
                           f"max {m['max']:>6.0f}ms  (성공 {m['n']}, 실패 {m['errors']})")
            if client.rate_limit_seen:
                typer.echo("[LATENCY] 한도 헤더")
                for group, headers in client.rate_limit_seen.items():
                    typer.echo(f"  {group}: {headers}")
            else:
                typer.echo("[LATENCY] 정상 응답에는 한도 헤더가 없습니다 (429 응답에서만 제공).")
            typer.echo(f"[LATENCY] HTTP 버전: {client.http_version}")
            burst = probe.measure_burst(client, codes[0])
            typer.echo(
                f"[LATENCY] 동시 {burst['n']}건 조회: 쉬다가 {burst['cold_ms']:.0f}ms → "
                f"연결 재사용 {burst['warm_ms']:.0f}ms "
                f"(차이 {burst['cold_ms'] - burst['warm_ms']:.0f}ms 가 연결 수립 비용)"
            )
            offset = probe.clock_offset_seconds(client)
            if offset is not None:
                typer.echo(f"[LATENCY] 시계 오차(내 PC - 서버): {offset:+.1f}s (±1s 해상도)")
                if abs(offset) > 2:
                    typer.echo("  주의: 2초 넘게 어긋나면 분 마감 시점을 잘못 잡습니다. "
                               "시간 동기화가 필요합니다.")
            if candle_lag:
                typer.echo("[LATENCY] 다음 분 경계에서 분봉 반영 지연 측정 중 (최대 70초)...")
                lag = probe.measure_candle_lag(client, codes[0])
                if not lag["target_seen"]:
                    typer.echo("  직전 1분봉이 없습니다. 장중이 아니거나 "
                               "그 1분에 체결이 없었습니다.")
                else:
                    changed = lag["last_change_after_boundary_ms"]
                    when = ("경계 시점에 이미 확정" if changed is None
                            else f"경계 +{changed:.0f}ms 까지 변경됨")
                    typer.echo(f"  직전 봉 확정: {when}")
                    new_bar = lag["new_bar_first_seen_ms"]
                    if new_bar is not None:
                        typer.echo(f"  새 봉 첫 등장: 경계 +{new_bar:.0f}ms")
                        if changed is not None and changed > new_bar:
                            typer.echo("  주의: 새 봉이 보인 뒤에도 직전 봉이 바뀌었습니다. "
                                       "'새 봉이 보이면 확정' 가정이 깨지므로 알려주세요.")
            rt = cfg.strategy.get("realtime", {})
            settle = float(rt.get("settle_seconds", 1.0)) * 1000
            start = float(rt.get("probe_start_seconds", 0.1)) * 1000
            worst = max(res["candles 1m (30봉)"]["p95"], res["orderbook"]["p95"])
            typer.echo(
                f"[LATENCY] 예상 신호 지연(분 마감 → 진입 결정): 새 봉이 바로 보이면 "
                f"약 {start + worst:.0f}ms, 안 보이면 최대 {settle + worst:.0f}ms"
            )
    except RuntimeError as exc:
        typer.echo(f"[ERROR] {exc}")
        raise typer.Exit(code=1) from None


# --- 백필 / 백테스트 (PROFIT_PLAN.md 1~3단계) ---
data_app = typer.Typer(help="수집 데이터 현황")
app.add_typer(data_app, name="data")


def _db_path() -> str:
    return AppConfig.load().app.get("database_path", "data/tradebot.sqlite")


def _open_db():
    from .db.database import connect

    path = _db_path()
    init_db(path)   # 스키마/마이그레이션을 최신으로 맞춘다
    return connect(path)


def _print_coverage(conn) -> None:
    from .db import repository as repo

    rows = repo.candle_coverage(conn, "1m")
    if not rows:
        typer.echo("[DATA] 1분봉 없음 — `tradebot backfill` 을 먼저 실행하세요.")
        return
    typer.echo("[DATA] 1분봉 보유 현황")
    for r in rows:
        typer.echo(
            f"  {r['symbol_id']:<12} {(r['security_type'] or '?'):<6} "
            f"{r['days']:>4}거래일 {r['bars']:>7}봉  "
            f"{r['first_ts'][:16]} ~ {r['last_ts'][:16]}  {r['name'] or ''}"
        )


@data_app.command("status")
def data_status() -> None:
    """종목별 1분봉 보유 범위(거래일 수)를 출력한다."""
    conn = _open_db()
    _print_coverage(conn)
    conn.close()


@app.command()
def backfill(
    interval: str = typer.Option("1m", "--interval", help="1m 또는 1d"),
    days: int = typer.Option(0, "--days", help="최근 N일까지만 (0 = API 가 주는 끝까지)"),
    symbol: list[str] = typer.Option(
        None, "--symbol", help="추가 종목 (예: KR:069500), 반복 가능"
    ),
    max_pages: int = typer.Option(1000, "--max-pages", help="종목당 최대 페이지(200봉/페이지)"),
) -> None:
    """관심종목의 과거 캔들을 받아 DB 에 쌓는다 (백테스트용 기존 데이터 확보)."""
    from datetime import datetime, timedelta

    from .api import TossClient
    from .collect.backfill import backfill_many
    from .db import repository as repo

    if interval not in ("1m", "1d"):
        typer.echo("interval 은 1m 또는 1d 만 가능합니다.")
        raise typer.Exit(code=1)
    targets = [
        (s["market"], s["code"], s.get("name"))
        for s in _load_favorites()["symbols"] if s.get("enabled", True)
    ]
    for extra in symbol or []:
        market, _, code = extra.partition(":")
        if not code:
            typer.echo(f"형식 오류: {extra} (KR:069500 처럼 입력)")
            raise typer.Exit(code=1)
        if (market, code) not in [(m, c) for m, c, _ in targets]:
            targets.append((market, code, None))
    if not targets:
        typer.echo("대상 종목이 없습니다. `tradebot favorites add` 로 등록하세요.")
        raise typer.Exit(code=1)

    since = datetime.now(repo.KST) - timedelta(days=days) if days > 0 else None
    conn = _open_db()
    try:
        with TossClient(Credentials.from_env()) as client:

            def report(item) -> None:
                if isinstance(item, tuple):
                    typer.echo(f"[FAIL] {item[0]} {item[1]}")
                    return
                end = "API 끝까지 받음" if item.exhausted else "중단(기간/페이지 한도)"
                typer.echo(
                    f"[BACKFILL] {item.symbol_id} +{item.inserted}봉 ({item.pages}페이지) "
                    f"{(item.oldest or '-')[:16]} ~ {(item.newest or '-')[:16]}  {end}"
                )

            backfill_many(client, conn, targets, interval, since=since, max_pages=max_pages,
                          on_result=report)
    except RuntimeError as exc:   # 자격증명 미설정
        typer.echo(f"[ERROR] {exc}")
        raise typer.Exit(code=1) from None
    if interval == "1m":
        _print_coverage(conn)
    conn.close()


def _fmt_metrics(m: dict) -> str:
    if m["n"] == 0:
        return "거래 0회"
    return (
        f"거래 {m['n']}회 | 기대값 {m['expectancy']:+.3%}/회 "
        f"(90% 구간 {m['ci_low']:+.3%} ~ {m['ci_high']:+.3%}) | "
        f"수익 마감 {m['positive_rate']:.0%} | "
        f"평균 익 {m['avg_win']:+.3%} / 손 {m['avg_loss']:+.3%} | "
        f"최대 연속손실 {m['max_consec_loss']} | 최대낙폭 {m['max_drawdown']:.2%}"
    )


def _fmt_combo(c: dict) -> str:
    return (
        f"TP {c['take_profit_rate']:+.1%} SL {c['stop_loss_rate']:+.1%} "
        f"하락 {c['max_drop_rate']:.1%}~{c['min_drop_rate']:.1%} "
        f"장초반 {c['skip_open_minutes']}분 제외 장세필터 {'on' if c['market_filter'] else 'off'}"
    )


@app.command()
def backtest(
    grid: bool = typer.Option(False, "--grid", help="가설 그리드 + 표본 외 검증"),
    save: bool = typer.Option(True, "--save/--no-save", help="결과를 DB 에 기록"),
    top: int = typer.Option(5, "--top", help="그리드 상위 N개 출력"),
    entry_model: str = typer.Option("open", "--entry-model", help="open / mid / worst"),
    latency_sweep: bool = typer.Option(
        False, "--latency-sweep", help="진입 지연 가정(open/mid/worst)별 결과 비교"
    ),
) -> None:
    """DB 의 과거 1분봉으로 웅덩이 전략을 리플레이한다 (실주문 없음)."""
    import uuid

    from .backtest import engine, runner
    from .db import repository as repo
    from .strategy.detector import DetectorParams

    cfg = AppConfig.load()
    costs_cfg = cfg.strategy.get("costs")
    det = DetectorParams.from_config(cfg.strategy)
    if entry_model not in ("open", "mid", "worst"):
        typer.echo("entry-model 은 open / mid / worst 중 하나입니다.")
        raise typer.Exit(code=1)
    from dataclasses import replace as _replace

    ex = _replace(engine.ExitParams.from_config(cfg.strategy), entry_model=entry_model)
    session = engine.SessionParams.from_config(cfg.strategy)
    limits = engine.LimitParams.from_config(cfg.risk, cfg.strategy)

    conn = _open_db()
    data, costs, groups = runner.load_data(conn, costs_cfg)
    if not data:
        typer.echo("[BACKTEST] 1분봉이 없습니다. `tradebot backfill` 을 먼저 실행하세요.")
        conn.close()
        raise typer.Exit(code=1)
    days = runner.all_days(data)
    typer.echo(f"[BACKTEST] 종목 {len(data)}개, {len(days)}거래일 ({days[0]} ~ {days[-1]})")
    if len(days) < 20:
        typer.echo("  주의: 20거래일 미만이라 결과를 신뢰하기 어렵습니다.")

    def _save(label, split, combo, m, trades):
        if not save:
            return
        run_id = f"bt_{uuid.uuid4().hex[:12]}"
        repo.insert_backtest_run(
            conn, run_id, label,
            runner.params_snapshot(det, ex, session, limits, costs_cfg, combo),
            split, str(days[0]), str(days[-1]), m, [t.to_dict() for t in trades],
        )
        conn.commit()
        typer.echo(f"  저장: backtest_runs.id = {run_id}")

    if latency_sweep:
        labels = {"open": "즉시(다음 봉 시가)", "mid": "약 30초 지연(시가·종가 중간)",
                  "worst": "1분 내 최악(다음 봉 고가)"}
        typer.echo("진입이 늦어질수록 기대값이 얼마나 깎이는지 본다. worst 에서도 양수면 "
                   "지연은 문제가 아니다.")
        for model, label in labels.items():
            res = runner.run_single(data, costs, groups, det,
                                    _replace(ex, entry_model=model), session, limits,
                                    runner.guard_filter(data, cfg.strategy))
            typer.echo(f"\n진입 가정: {label}")
            for group, g in res["groups"].items():
                typer.echo(f"  [{group}] {_fmt_metrics(g['metrics'])}")
        conn.close()
        return
    if not grid:
        res = runner.run_single(data, costs, groups, det, ex, session, limits,
                                runner.guard_filter(data, cfg.strategy))
        typer.echo(f"설정: {_fmt_combo(res['combo'])}")
        for group, g in res["groups"].items():
            typer.echo(f"\n[{group}] 종목 {len(g['symbols'])}개 / {g['days']}거래일")
            typer.echo(f"  {_fmt_metrics(g['metrics'])}")
            _save("single", f"all:{group}", res["combo"], g["metrics"], g["trades"])
    else:
        from .backtest import verdict as verdict_mod

        bt_cfg = cfg.strategy.get("backtest")
        guard = cfg.strategy.get("market_guard")
        # 같은 검증 구간을 여러 규칙으로 볼수록 기준을 높인다 (화면의 "과거로 시험"과 같은 기록).
        looks = verdict_mod.register_looks(
            conn, data, groups, bt_cfg,
            verdict_mod.rules_hash(det, ex, session, limits, costs_cfg, bt_cfg, guard))
        res = runner.run_grid(data, costs, groups, det, ex, session, limits, bt_cfg,
                              {g: v["alpha"] for g, v in looks.items()}, guard)
        if not res["market_filter_available"]:
            typer.echo("  참고: 지수 대용 종목의 1분봉이 없어 장세 필터 조합은 건너뜁니다.")
        typer.echo(f"가설 조합 {res['n_combos']}개")
        for group, g in res["groups"].items():
            typer.echo(
                f"\n[{group}] 종목 {len(g['symbols'])}개 / 표본 내 {g['train_days']}일, "
                f"표본 외 {g['test_days']}일"
            )
            typer.echo("  표본 내 상위:")
            for row in g["rows"][:top]:
                typer.echo(f"    {_fmt_combo(row['combo'])}")
                typer.echo(f"      {_fmt_metrics(row['in_sample'])}")
            best = g["best"]
            if best:
                typer.echo(f"  선택: {_fmt_combo(best['combo'])}")
                typer.echo(f"  표본 외: {_fmt_metrics(best['out_of_sample'])}")
                _save("grid", f"out_of_sample:{group}", best["combo"],
                      best["out_of_sample"], best["trades"])
                st = g["stress"]
                near = "없음" if st["siblings"] is None else f"{st['siblings']:+.3%}"
                typer.echo(f"  불리하게 가정: 비용 +0.05%p {st['cost']:+.3%} / "
                           f"목표가 한 칸 통과 {st['strict_fill']:+.3%} / 이웃 조합 중앙값 {near}")
            seen = looks.get(group, {}).get("looks", 1)
            if seen > 1:
                typer.echo(f"  이 검증 구간을 {seen}가지 규칙으로 봤다 → 신뢰구간을 "
                           f"{1 - looks[group]['alpha']:.1%} 로 넓혀 판정")
            verdict = "통과" if g["passed"] else "미통과"
            why = "" if g["passed"] else f" — {'; '.join(g['reasons'])}"
            typer.echo(f"  판정: {verdict}{why}")
        typer.echo(
            "\n통과 = 표본 외 기대값과 거래일 단위 신뢰구간 하한이 양수이고, 비용이 0.05%p 더 "
            "들거나 목표가를 한 칸 지나쳐야 팔린다고 봐도 남으며, 이웃 조합들도 남는 것. "
            "미통과면 실거래로 가지 않는다 (docs/PROFIT_PLAN.md)."
        )
    conn.close()


# --- 학습 루프 명령 (LEARNING_SYSTEM.md §9) — Phase 3~4 에서 구현 ---
model_app = typer.Typer(help="모델 레지스트리 (list/rollback)")
app.add_typer(model_app, name="model")

_TODO = "(구현 예정 — IMPLEMENTATION_PLAN Phase 4)"


@app.command()
def label(date: str = typer.Option(..., "--date", help="YYYY-MM-DD")) -> None:
    """청산 결과 라벨링 + training_examples 적재."""
    typer.echo(f"[LABEL] {date} {_TODO}")


@app.command()
def dataset(action: str = typer.Argument("build")) -> None:
    """학습 데이터셋 재구성(누수 검증 포함)."""
    typer.echo(f"[DATASET] {action} {_TODO}")


@app.command()
def train(
    target: str = typer.Option("hit_tp_before_sl", "--target"),
    algo: str = typer.Option("logreg", "--algo"),
) -> None:
    """모델 후보 학습 + 확률 보정."""
    typer.echo(f"[TRAIN] target={target} algo={algo} {_TODO}")


@app.command()
def evaluate(last: str = typer.Option("30d", "--last")) -> None:
    """워크포워드 검증 지표 출력."""
    typer.echo(f"[EVALUATE] last={last} {_TODO}")


@app.command()
def gate() -> None:
    """현재 후보 모델의 승격 게이트 통과 여부 점검."""
    typer.echo(f"[GATE] {_TODO}")


@app.command()
def promote(version: str = typer.Option(..., "--version")) -> None:
    """게이트 통과 모델을 active 로 승격."""
    typer.echo(f"[PROMOTE] {version} {_TODO}")


@app.command()
def drift() -> None:
    """성능·feature 드리프트 점검 (발동 시 auto mode 비활성화 권고)."""
    typer.echo(f"[DRIFT] {_TODO}")


@model_app.command("list")
def model_list() -> None:
    typer.echo(f"[MODEL] list {_TODO}")


@model_app.command("rollback")
def model_rollback(to: str = typer.Option(..., "--to")) -> None:
    typer.echo(f"[MODEL] rollback → {to} {_TODO}")


if __name__ == "__main__":
    app()


# ---- 하루 한 번 점검 ("천천히", docs/SLOW_MODE.md) -------------------------------
@slow_app.command("check")
def slow_check() -> None:
    """오늘의 점검: 일별 가격을 받아 두 가지 규칙의 상태를 계산하고, 바뀐 것을 알려 준다.

    주문은 넣지 않는다. 가격을 받지 못하면 판단하지 않는다.
    """
    from datetime import datetime, timezone

    from .slow import calendar, prices, runner
    from .slow.settings import SlowConfig

    cfg = SlowConfig.load()
    if not cfg.pairs:
        typer.echo("config/slow.yaml 에 점검할 종목 짝(pairs)이 없어요.")
        raise typer.Exit(1)
    conn = _open_db()
    try:
        out = runner.run(conn, cfg, prices.default_source(cfg.source),
                         datetime.now(timezone.utc), calendar.slow_day())
    finally:
        conn.close()
    for line in runner.lines(out, cfg):
        typer.echo(line)
    if not out.result.ok:
        raise typer.Exit(1)
    for title, body in out.notices:
        _slow_notify(title, body)


def _slow_notify(title: str, body: str) -> None:
    """알림을 켜 두었으면 보낸다. 보내지 못해도 점검 결과는 그대로다."""
    from . import notify

    ncfg = notify.NotifyConfig.from_env()
    if not ncfg.ready:
        return
    try:
        notify.send(ncfg, title, body)
    except notify.NotifyError as exc:
        typer.echo(f"  (알림을 보내지 못했어요: {exc})")


@slow_app.command("size")
def slow_size(
    total: float = typer.Option(0, "--total", help="이 방식에 쓸 전체 금액 (원)"),
    max_loss: float = typer.Option(0, "--max-loss", help="견딜 수 있는 가장 큰 손실 (원)"),
    trend_weight: float = typer.Option(-1, "--trend-weight",
                                       help="추세 주머니의 비중 (0~1). 비우면 낼 수 있는 최대"),
    panic_weight: float = typer.Option(0, "--panic-weight",
                                       help="공포 주간 주머니의 비중 (0~1). 0 이면 끔"),
    pledge: str = typer.Option("", "--pledge", help="자기 말로 적는 약속 한 줄"),
) -> None:
    """크기를 정한다. 견딜 손실을 지난 기록의 가장 깊은 하락으로 나눠 최대 비중을 계산한다.

    옵션 없이 부르면 지금 정해 둔 크기와 가장 나빴던 경우만 보여 준다.
    늘리는 변경은 다음 거래일부터 적용된다.
    """
    from .slow import calendar, ledger, runner, sizing
    from .slow.settings import SlowConfig

    cfg = SlowConfig.load()
    if not cfg.pairs:
        typer.echo("config/slow.yaml 에 점검할 종목 짝(pairs)이 없어요.")
        raise typer.Exit(1)
    conn = _open_db()
    try:
        pair = cfg.pairs[0]
        try:
            worst = sizing.worst_case(conn, cfg, pair)
        except sizing.SizingError as exc:
            typer.echo(str(exc))
            raise typer.Exit(1) from None
        made = "일부는 계산으로 만든 값" if worst.synthetic else "실제 가격"
        typer.echo(f"[{pair.name}] 지난 기록에서 가장 나빴던 경우 ({worst.since} 부터, {made})")
        typer.echo(f"  추세 주머니 ({pair.hold}): 가장 깊은 하락 −{worst.trend_drawdown:.0%}")
        typer.echo(f"  공포 주간 주머니 ({pair.panic_symbol}): 한 번에 −{worst.panic_trade:.0%}")
        today = calendar.slow_day()
        if total > 0 or max_loss > 0:
            before = sizing.current(conn, today)
            try:
                c = sizing.commit(conn, worst, today, total=total, max_loss=max_loss,
                                  trend_weight=None if trend_weight < 0 else trend_weight,
                                  panic_weight=panic_weight, pledge=pledge,
                                  drawdown=runner.drawdown_now(conn, cfg, today),
                                  block_below=runner.DRAWDOWN_BLOCK)
            except sizing.SizingError as exc:
                typer.echo(f"받지 않았어요: {exc}")
                raise typer.Exit(1) from None
            when = ("오늘부터 적용돼요" if c.effective_from <= today else
                    f"늘리는 변경이라 {c.effective_from} 부터 적용돼요")
            typer.echo(f"저장했어요. {when}.")
            for note in runner.size_changed(conn, cfg, before, c, today):
                typer.echo(f"  {note}")
        for label, c in (("지금", sizing.current(conn, today)),
                         ("기다리는 변경", sizing.waiting(conn, today))):
            if c is None:
                continue
            loss = sizing.worst_loss(c.total_amount, c.trend_weight, c.panic_weight, worst)
            typer.echo(f"{label}: 전체 {c.total_amount:,.0f}원 · 견딜 손실 {c.max_loss:,.0f}원")
            typer.echo(f"  추세 주머니 {c.trend_weight:.0%} ({ledger.won(c.trend_amount)}) · "
                       f"공포 주간 주머니 {c.panic_weight:.0%} ({ledger.won(c.panic_amount)})")
            typer.echo(f"  지난 기록의 가장 나빴던 경우를 다시 겪으면 약 {loss:,.0f}원을 잃어요")
            if c.pledge:
                typer.echo(f"  내가 적은 약속: {c.pledge}")
        if sizing.current(conn, today) is None and sizing.waiting(conn, today) is None:
            limit = sizing.max_trend_weight(1.0, 0.2, 0.0, worst)
            typer.echo("아직 정하지 않았어요. 예: 전체의 20%까지 견딘다면 추세 주머니는 최대 "
                       f"{limit:.0%}예요.")
        typer.echo("앞으로 더 나쁜 일이 없다는 보장은 없어요. 계산된 값은 상한입니다.")
    finally:
        conn.close()


@slow_app.command("tasks")
def slow_tasks() -> None:
    """할 일 목록 (대기 중인 것과 최근에 끝난 것)."""
    from .slow import ledger

    conn = _open_db()
    try:
        items = ledger.tasks(conn, limit=20)
        open_again = {t.id for t in ledger.declined(conn)}
    finally:
        conn.close()
    if not items:
        typer.echo("할 일이 없어요.")
    label = {"pending": "대기", "done": "했음", "skipped": "안 함", "superseded": "취소됨",
             "expired": "버림"}
    for t in items:
        late = " (늦음)" if t.late else ""
        typer.echo(f"{t.id:3d}번 [{label.get(t.status, t.status)}] {t.due_day} "
                   f"{ledger.headline(t)}{late} · {t.reason}")
        if t.id in open_again:
            typer.echo("      규칙과 다르게 가고 있어요. 마음이 바뀌면 "
                       f"`tradebot slow reopen {t.id}`")


@slow_app.command("done")
def slow_done(
    task_id: int,
    price: float = typer.Option(0, "--price", help="체결 가격 (선택)"),
    qty: float = typer.Option(0, "--qty", help="수량 (선택)"),
    skip: bool = typer.Option(False, "--skip", help="하지 않기로 했다고 적는다"),
) -> None:
    """할 일을 직접 한 뒤 '했어요'라고 적는다. 주문은 토스 앱에서 직접 넣는다."""
    from .config import today_kst
    from .slow import ledger

    conn = _open_db()
    try:
        task = ledger.mark(conn, task_id, "skipped" if skip else "done", today_kst(),
                           price or None, qty or None)
    except ValueError as exc:
        typer.echo(str(exc))
        raise typer.Exit(1) from None
    finally:
        conn.close()
    typer.echo(f"{task.id}번을 {'하지 않은 것으로' if skip else '한 것으로'} 적었어요: "
               f"{ledger.headline(task)}")
    if skip:
        typer.echo("  규칙의 상태가 다시 바뀌기 전에는 같은 일을 또 만들지 않아요. 마음이 바뀌면 "
                   f"`tradebot slow reopen {task.id}`")


@slow_app.command("reopen")
def slow_reopen(task_id: int) -> None:
    """'안 했어요'로 적은 일을 다시 할 일로 되돌린다 (규칙이 아직 그 일을 하라고 할 때만)."""
    from .slow import ledger
    from .slow.settings import SlowConfig

    conn = _open_db()
    try:
        task = ledger.reopen(conn, SlowConfig.load(), task_id)
    except ValueError as exc:
        typer.echo(str(exc))
        raise typer.Exit(1) from None
    finally:
        conn.close()
    typer.echo(f"{task.id}번을 다시 할 일로 되돌렸어요: {ledger.headline(task)}")


@slow_app.command("history")
def slow_history(
    refresh: bool = typer.Option(False, "--refresh", help="가격을 새로 받은 뒤 계산한다"),
) -> None:
    """지난 성적표: 같은 규칙을 지난 가격에 돌리면 어땠는지. 가장 나빴던 것부터 보여 준다.

    지나간 가격으로 계산한 값이고, 앞으로의 결과를 약속하지 않는다.
    """
    from datetime import datetime, timezone

    from .slow import history, prices
    from .slow.settings import SlowConfig

    cfg = SlowConfig.load()
    conn = _open_db()
    try:
        have = conn.execute("SELECT COUNT(*) FROM slow_prices").fetchone()[0]
        if refresh or not have:
            failed = prices.refresh(conn, prices.default_source(cfg.source), cfg.symbols(),
                                    datetime.now(timezone.utc))
            for symbol, why in failed.items():
                typer.echo(f"  받지 못함: {symbol} ({why})")
        for pair in cfg.pairs:
            signal, hold = prices.load(conn, pair.signal), prices.load(conn, pair.hold)
            rate = prices.load(conn, cfg.rate_index)
            fear = prices.load(conn, cfg.fear_index)
            if not len(signal) or not len(hold):
                typer.echo(f"{pair.name}: 가격이 없어요. `tradebot slow history --refresh`")
                continue
            for line in _slow_report(
                    cfg, pair,
                    history.trend_history(pair, signal, hold, cfg, rate if len(rate) else None),
                    history.panic_history(pair, signal, prices.load(conn, pair.panic_symbol),
                                          fear, cfg)):
                typer.echo(line)
    finally:
        conn.close()


def _slow_report(cfg, pair, trend: dict, panic: dict) -> list[str]:
    pct = lambda x: f"{x * 100:+.1f}%"  # noqa: E731
    lines = [f"[{pair.name}] 판단 {pair.signal} · 보유 {pair.hold} ({pair.leverage}배)", ""]
    lines.append(f"추세 규칙: {pair.signal} 종가가 {cfg.trend.sma_days}일 평균 위면 {pair.hold} 를 "
                 "들고, 아래면 현금")
    if not trend["periods"]:
        lines.append("  기록이 모자라 계산하지 못했어요.")
    if trend.get("synthetic"):
        lines.append(f"  {pair.hold} 의 실제 가격은 {trend['real_from']} 부터예요. 그 전은 "
                     "(지수 수익률 × 배수 − 이자 − 보수)로 만든 계산값입니다.")
    for p in trend["periods"]:
        rule, hold, index = p["rule"], p["hold_always"], p["index"]
        lines.append(f"  [{p['label']}] {rule.start} ~ {rule.end}")
        lines.append(f"    가장 깊은 하락 {rule.max_drawdown * 100:.0f}% · 가장 나빴던 해 "
                     f"{rule.worst_year}년 {pct(rule.worst_year_return)}")
        lines.append(f"    규칙대로: 연 {pct(rule.cagr)} · 갈아탄 횟수 한 해 "
                     f"{p['switches_per_year']:.1f}번 · 들고 있던 날 {p['time_in_market']:.0%}")
        lines.append(f"    {pair.hold} 를 계속 들었다면: 연 {pct(hold.cagr)}, 가장 깊은 하락 "
                     f"{hold.max_drawdown * 100:.0f}%")
        lines.append(f"    {pair.signal} 를 계속 들었다면: 연 {pct(index.cagr)}, 가장 깊은 하락 "
                     f"{index.max_drawdown * 100:.0f}%")
    if trend["changes"]:
        day, state = trend["changes"][-1]
        text = "들고 있기" if state == "hold" else "현금으로 있기"
        lines.append(f"  가장 최근에 바뀐 날: {day} → {text}")
    lines.append("")
    lines.append(f"공포 주간 규칙: {cfg.panic.lookback_days}거래일 수익률이 지난 1년 중 하위 "
                 f"{cfg.panic.percentile:.0%} 이고 공포 지수 {cfg.panic.vix_min:.0f} 이상이면, "
                 f"다음 날 {panic['symbol']} 를 사서 {cfg.panic.hold_days}거래일 뒤에 판다")
    if not panic["n"]:
        lines.append("  지난 기록에 신호가 없었어요.")
    else:
        worst = min(panic["events"], key=lambda e: e["return"])
        lines.append(f"  {panic['start']} ~ {panic['end']} · {panic['n']}번 "
                     f"(한 해 {panic['per_year']:.1f}번)")
        lines.append(f"    가장 나빴던 한 번 {pct(panic['worst'])} ({worst['signal_day']})")
        lines.append(f"    평균 {pct(panic['mean'])} · 이익으로 끝난 비율 "
                     f"{panic['win_rate']:.0%} · 아무 날에나 샀을 때 평균 "
                     f"{pct(panic['anyday_mean'])}")
        last = panic["events"][-1]
        lines.append(f"    가장 최근: {last['signal_day']} 신호 → {pct(last['return'])}")
    lines += ["", "지나간 가격으로 계산한 값입니다. 앞으로의 결과를 약속하지 않습니다.",
              "비용은 갈아탈 때마다 한쪽 "
              f"{cfg.switch_cost * 100:.2f}% 로 넣었고, 세금과 환율은 넣지 않았습니다.", ""]
    return lines


@slow_app.command("follow")
def slow_follow() -> None:
    """따라가기 기록: 크기를 정한 날부터 '규칙대로였다면'과 '내 기록'을 달마다 나란히 보여 준다."""
    from .slow import calendar, runner, sizing, track
    from .slow.settings import SlowConfig

    cfg = SlowConfig.load()
    conn = _open_db()
    try:
        c = sizing.current(conn, calendar.slow_day())
        f = track.follow(conn, cfg, cfg.pairs[0], c) if cfg.pairs else None
        now_mode = runner.mode(conn)
    finally:
        conn.close()
    if c is None or f is None:
        typer.echo("아직 기록이 없어요. 크기를 정한 뒤(`tradebot slow size`) 첫 거래일의 종가가 "
                   "들어오면 시작돼요.")
        return
    label = "연습으로 따라가는 중" if now_mode == "practice" else "직접 주문하며 따라가는 중"
    typer.echo(f"{f['since']} 부터 {f['days']}거래일 · {label} · 시작 {c.total_amount:,.0f}원")
    for name, s in (("규칙대로였다면", f["rule"]), ("내 기록", f["mine"])):
        typer.echo(f"  {name}: {s.value:,.0f}원 ({s.change * 100:+.1f}%) · 고점 대비 "
                   f"{s.drawdown * 100:.1f}%")
    for m in f["monthly"]:
        typer.echo(f"    {m['month']}  규칙대로 {m['rule'] * 100:+6.1f}%   내 기록 "
                   f"{m['mine'] * 100:+6.1f}%")
    typer.echo("환율과 세금은 넣지 않았고, 현금으로 있는 돈의 이자는 0 으로 쳤어요.")


@slow_app.command("audit")
def slow_audit(days: int = typer.Option(30, "--days", help="최근 며칠의 기록을 볼지")) -> None:
    """규칙 대조: 기록해 둔 신호를 지금의 가격으로 다시 계산해 어긋난 날을 찾는다."""
    from .slow import audit
    from .slow.settings import SlowConfig

    cfg = SlowConfig.load()
    conn = _open_db()
    try:
        found = [m for pair in cfg.pairs for m in audit.recheck(conn, cfg, pair, days)]
    finally:
        conn.close()
    if not found:
        typer.echo(f"최근 {days}거래일의 기록이 다시 계산한 값과 모두 같아요.")
    for m in found:
        typer.echo(f"[확인 필요] {m.day} {m.rule}: 기록 {m.recorded} / 다시 계산 {m.recomputed}")
    if found:
        raise typer.Exit(1)


@slow_app.command("mode")
def slow_mode(
    real: bool = typer.Option(False, "--real", help="직접 주문하며 따라가는 것으로 바꾼다"),
    practice: bool = typer.Option(False, "--practice", help="연습으로 따라가는 것으로 바꾼다"),
) -> None:
    """연습으로 따라가는지, 직접 주문하며 따라가는지 적어 둔다. 어느 쪽이든 주문은 넣지 않는다."""
    from .config import today_kst
    from .slow import runner

    conn = _open_db()
    try:
        changed = real != practice and runner.set_mode(
            conn, "real" if real else "practice", today_kst())
        now_mode = runner.mode(conn)
    finally:
        conn.close()
    if changed:
        typer.echo("바꿨어요. 연습과 직접의 기록은 섞지 않아요: 따라가기 기록을 오늘부터 새로 "
                   "세고, 대기 중이던 일은 거뒀습니다. `tradebot slow check` 를 한 번 돌려 주세요.")
    typer.echo("지금은 직접 주문하며 따라가는 중이에요. 알림에 [연습] 표시가 붙지 않아요."
               if now_mode == "real" else
               "지금은 연습으로 따라가는 중이에요. 실제 돈 없이 알림과 '했어요'만 해 봅니다.")

