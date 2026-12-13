"""로컬 웹 서버: 화면(index.html) 한 장과 JSON API.

보안: 기본은 이 컴퓨터(127.0.0.1)에서만 연다.
- Host 가 이 컴퓨터를 가리켜야 하고 (DNS 리바인딩 차단)
- 값을 바꾸는 요청은 X-Tradebot: 1 헤더가 있어야 한다 (다른 웹사이트가 몰래 보내는 요청 차단.
  브라우저는 사용자 지정 헤더가 붙은 교차 출처 요청을 사전 확인 없이 보내지 않는다).
- 휴대폰 접속(--phone)을 켜면 다른 기기는 접속 코드를 넣어야 하고, 키 입력은 못 한다 (access.py).
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .. import favorites, notify
from ..config import (
    AppConfig,
    cancel_pending,
    next_weekday,
    save_credentials,
    save_env_values,
    save_local_overrides,
    today_kst,
)
from ..slow import calendar as slow_calendar
from ..slow import ledger as slow_ledger
from ..slow import runner as slow_runner
from ..slow import sizing as slow_sizing
from ..slow import view as slow_view
from ..slow.settings import SlowConfig
from . import qr, service
from .access import (
    COOKIE,
    OUTSIDE_ENV,
    SESSION_SECONDS,
    Access,
    client_allowed,
    host_allowed,
    is_loopback,
    lan_addresses,
    local_name,
    normalize_outside,
    outside_is_public,
    outside_url,
    vpn_address,
)
from .runtime import UiApp, has_keys


def _number(value: Any, label: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise ApiError(400, f"{label}: 숫자를 넣어 주세요") from None
    if out != out or out in (float("inf"), float("-inf")):
        raise ApiError(400, f"{label}: 숫자를 넣어 주세요")
    return out


def _optional(value: Any) -> float | None:
    return None if value in (None, "", 0, "0") else _number(value, "값")

STATIC = Path(__file__).with_name("static")
MAX_BODY = 64 * 1024
# 앞에 터널·프록시가 서 있다는 표시. 이런 요청은 이 컴퓨터에서 온 것처럼 보여도 믿지 않는다
PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP",
                 "Forwarded", "Via", "CF-Connecting-IP", "CF-Ray", "Tailscale-User-Login",
                 "Ngrok-Agent-Ips", "X-Original-Forwarded-For")
# 홈 화면에 추가할 때 휴대폰이 받아 가는 파일들. 민감한 내용이 없어서 접속 코드 없이도 준다
PUBLIC_FILES = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-180.png": ("icon-180.png", "image/png"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/apple-touch-icon.png": ("icon-180.png", "image/png"),
    "/favicon.ico": ("icon-192.png", "image/png"),
}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message
        super().__init__(message)


def build_status(app: UiApp, remote: bool = False,
                 phone: dict[str, Any] | None = None) -> dict[str, Any]:
    """remote: 다른 기기(휴대폰)에서 보는 중인가. phone: 이 컴퓨터에서만 보여줄 접속 안내."""
    cfg = AppConfig.load()
    state = app.load_state()
    conn = app.db()
    try:
        now = app.now_fn()
        hist = service.history(conn, cfg, limit=50)
        live = app.live_positions()
        hold = int(cfg.strategy.get("exit", {}).get("max_hold_minutes", 15))
        positions = []
        for t in hist["trades"]:
            last = live.get(t["signal_id"])
            if not t["open"] or last is None:
                continue        # 지금 감시 중인 것만 '진행 중'으로 보여준다
            pos = dict(t)
            pos["last"] = last
            pos["gross_now"] = round((last - t["entry_price"]) * t["qty"])
            deadline = datetime.fromisoformat(t["entry_time"]) + timedelta(minutes=hold)
            pos["deadline"] = deadline.isoformat(timespec="seconds")
            positions.append(pos)
        watching = app.watch_task.snapshot()
        cover = service.coverage(conn)
        paper = service.paper_stats(conn, cfg)
        events = service.today_events(conn, cfg, now.date())
        day = now.date().isoformat()
        todays = [t for t in hist["trades"] if t["entry_time"][:10] == day]
        signals_today = len(todays)
        closed_today = [t for t in todays if "amounts" in t]
        guard = service.guard_summary(cfg, app.guard_usage(conn, cfg))
        totals = service.period_totals(conn, cfg, now.date())
    finally:
        conn.close()
    auth = state.get("auth") or {}
    verdict = (state.get("backtest") or {}).get("verdict")
    match = service.rules_match(cfg, state.get("backtest"))
    session = [e for e in app.session_events() if e["at"][:10] == now.date().isoformat()]
    n_symbols = (3 if app.demo else
                 sum(1 for x in favorites.load()["symbols"] if x.get("enabled", True)))
    return {
        "remote": remote, "phone": None if remote else phone,
        "demo": app.demo, "mode": "paper", "now": now.isoformat(timespec="seconds"),
        "in_session": app.in_session(), "has_keys": has_keys(), "connected": bool(auth.get("ok")),
        "holiday": app.holiday(), "guard": guard, "throttled": app.throttled(),
        "quote_age": app.quote_age(), "totals": totals,
        "watch": watching,
        "counts": {"symbols": n_symbols, "signals_today": signals_today, "open": len(positions)},
        "positions": positions,
        "today": {"closed": len(closed_today),
                  "net": sum(t["amounts"]["net"] for t in closed_today),
                  "trades": closed_today[:10]},
        "watchlist": app.watchlist(),
        "journey": service.journey(connected=bool(auth.get("ok")), has_keys=has_keys(),
                                   cover_days=cover["days"], verdict=verdict, paper=paper,
                                   demo=app.demo, rules_match=match["match"]),
        "economics": service.economics(cfg),
        "events": sorted(events + session, key=lambda e: e["at"], reverse=True)[:12],
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    app: UiApp            # make_server() 가 채운다
    access: Access
    force_remote = False  # 테스트용: 이 컴퓨터에서 온 요청도 다른 기기처럼 다룬다

    def log_message(self, *args) -> None:    # 터미널을 어지럽히지 않는다
        pass

    # ---- 공통 ----
    def _send(self, status: int, body: bytes, ctype: str,
              headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: Any, status: int = 200,
              headers: dict[str, str] | None = None) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8", headers)

    def _host_ok(self) -> bool:
        return host_allowed(self.headers.get("Host") or "", self.access.phone, outside_url())

    def _client(self) -> str:
        return str(self.client_address[0])

    def _remote(self) -> bool:
        """다른 기기(휴대폰)에서 온 요청인가.

        같은 컴퓨터의 터널·프록시 프로그램이 바깥 요청을 대신 전달하면 주소는 127.0.0.1 로 보인다.
        그런 요청을 '이 컴퓨터의 주인'으로 믿으면 접속 코드 없이 다 열리므로, 전달 흔적이 있으면
        다른 기기로 다룬다.
        """
        if self.force_remote or not is_loopback(self._client()):
            return True
        return any(self.headers.get(name) for name in PROXY_HEADERS)

    def _session(self) -> str | None:
        try:
            morsel = SimpleCookie(self.headers.get("Cookie") or "").get(COOKIE)
        except CookieError:
            return None
        return morsel.value if morsel else None

    def _signed_in(self) -> bool:
        return not self._remote() or self.access.valid(self._session())

    def _phone_info(self) -> dict[str, Any]:
        """이 컴퓨터의 화면에만 보여주는 휴대폰 접속 안내."""
        port = self.server.server_address[1]
        if not self.access.phone:
            return {"enabled": False, "urls": [], "code": "", "qr": None, "name_url": "",
                    "devices": 0, "outside": None}
        out = outside_url()
        vpn = vpn_address()
        outside = {      # 집 밖에서 여는 주소 (VPN). QR 은 그 주소로 한 번 들어와 두기 위한 것
            "url": out, "public": outside_is_public(out) if out else False,
            "suggest": f"http://{vpn}:{port}" if vpn else "",
            "qr": list(qr.matrix(f"{out}/?code={self.access.code}")) if out else None,
        }
        urls = [f"http://{ip}:{port}" for ip in lan_addresses()]
        name = local_name()
        # 카메라로 찍으면 주소와 접속 코드가 한 번에 들어가는 QR (첫 번째 주소 기준)
        rows = list(qr.matrix(f"{urls[0]}/?code={self.access.code}")) if urls else None
        return {"enabled": True, "code": self.access.code, "urls": urls, "qr": rows,
                "name_url": f"http://{name}:{port}" if name else "",
                "devices": self.access.count(), "outside": outside}

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ApiError(413, "요청이 너무 커요")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise ApiError(400, "요청 형식이 잘못됐어요") from None
        if not isinstance(data, dict):
            raise ApiError(400, "요청 형식이 잘못됐어요")
        return data

    def _run(self, fn) -> None:
        try:
            if not self._host_ok():
                raise ApiError(403, "이 컴퓨터에서만 열 수 있어요")
            if self._remote() and not (self.access.phone
                                       and client_allowed(self._client(), bool(outside_url()))):
                raise ApiError(403, "이 컴퓨터에서만 열 수 있어요")
            fn()
        except ApiError as exc:
            self._json({"error": exc.message}, exc.status)
        except ValueError as exc:
            self._json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001 - 화면에는 일반 메시지만 보여준다
            self._json({"error": f"처리하지 못했어요 ({type(exc).__name__})"}, 500)

    # ---- 휴대폰 알림 ----
    def _save_notify(self, body: dict[str, Any]) -> dict[str, Any]:
        cur = notify.NotifyConfig.from_env()
        channel = str(body.get("channel", "")).strip().lower()
        if channel not in ("", *notify.CHANNELS):
            raise ApiError(400, "알림 방법을 다시 골라 주세요")
        values = {"TRADEBOT_NOTIFY": channel}
        for key, name in (("on_entry", "TRADEBOT_NOTIFY_ENTRY"),
                          ("on_exit", "TRADEBOT_NOTIFY_EXIT")):
            if key in body:             # 안 보낸 항목은 지금 값을 그대로 둔다
                values[name] = "1" if body[key] else "0"
        token = str(body.get("telegram_token", "")).strip()
        if token:
            head, _, tail = token.partition(":")
            if not (head.isdigit() and 20 <= len(tail) <= 80
                    and all(c.isalnum() or c in "_-" for c in tail)):
                raise ApiError(400, "텔레그램 토큰 모양이 아니에요 (숫자:영문자 형태)")
            values["TRADEBOT_TELEGRAM_TOKEN"] = token
            values["TRADEBOT_TELEGRAM_CHAT"] = ""         # 봇이 바뀌면 대화방도 다시 찾는다
        elif channel == "telegram" and not cur.telegram_token:
            raise ApiError(400, "텔레그램 봇 토큰을 넣어 주세요")
        if channel == "ntfy" and (not cur.ntfy_topic or body.get("new_topic")):
            values["TRADEBOT_NTFY_TOPIC"] = notify.new_topic()
        save_env_values(values)
        return service.notify_summary(notify.NotifyConfig.from_env(), self.app.notifier.last,
                                      False)

    def _test_notify(self) -> dict[str, Any]:
        cfg = notify.NotifyConfig.from_env()
        try:
            if cfg.channel == "telegram" and cfg.telegram_token and not cfg.telegram_chat:
                save_env_values({"TRADEBOT_TELEGRAM_CHAT": notify.find_telegram_chat(cfg)})
            self.app.notifier.send_now(
                "웅덩이 트레이더 · 시험 알림",
                "이 알림이 보이면 연결된 거예요. 신호가 오면 여기로 알려 드릴게요.\n"
                "연습 매매 · 실제 주문 없음")
        except notify.NotifyError as exc:
            return {"ok": False, "message": str(exc)}
        return {"ok": True, "message": "시험 알림을 보냈어요. 휴대폰을 확인해 주세요"}

    # ---- GET ----
    def do_GET(self) -> None:
        self._run(self._get)

    def _get(self) -> None:
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        app = self.app
        if url.path in PUBLIC_FILES:
            name, ctype = PUBLIC_FILES[url.path]
            return self._send(200, (STATIC / name).read_bytes(), ctype)
        if url.path in ("/", "/index.html"):
            # 접속 코드를 넣기 전에는 코드 입력 화면만 보여준다
            page = "index.html" if self._signed_in() else "login.html"
            return self._send(200, (STATIC / page).read_bytes(), "text/html; charset=utf-8")
        if not self._signed_in():
            raise ApiError(401, "접속 코드를 먼저 넣어 주세요")
        if url.path == "/api/status":
            return self._json(build_status(app, self._remote(), self._phone_info()))
        cfg = AppConfig.load()
        if url.path == "/api/favorites":
            return self._json({"symbols": app.favorites_checked(cfg), "demo": app.demo})
        if url.path == "/api/settings":
            auth = app.load_state().get("auth") or {}
            alerts = service.notify_summary(notify.NotifyConfig.from_env(), app.notifier.last,
                                            self._remote())
            return self._json({"values": service.read_settings(cfg), "has_keys": has_keys(),
                               "pending": service.pending_settings(),
                               "notify": alerts,
                               "auth": auth, "economics": service.economics(cfg),
                               "watching": app.watch_task.snapshot()["state"] == "running"})
        conn = app.db()
        try:
            if url.path == "/api/slow":
                out = slow_view.overview(conn, SlowConfig.load(), slow_calendar.slow_day())
                out.update(check=app.slow_task.snapshot(), remote=self._remote(),
                           demo=app.demo)
                return self._json(out)
            if url.path == "/api/history":
                hist = service.history(conn, cfg)
                live = app.live_positions()
                for t in hist["trades"]:
                    # 프로그램이 중간에 꺼져 결과를 못 본 매매는 '확인 못 함'으로 표시한다
                    t["stale"] = t["invalid"] or (bool(t["open"])
                                                  and t["signal_id"] not in live)
                hist["paper"] = service.paper_stats(conn, cfg)   # 지금 규칙으로 한 거래 수
                hist["shadow"] = service.shadow_stats(conn, cfg)
                return self._json(hist)
            if url.path == "/api/signal":
                detail = service.signal_detail(conn, cfg, q.get("id", ""))
                if detail is None:
                    raise ApiError(404, "그 신호를 찾을 수 없어요")
                trade = detail.get("trade") or {}
                if trade.get("open"):
                    detail["last"] = app.live_positions().get(detail["signal_id"])
                    trade["stale"] = detail["last"] is None
                    hold = timedelta(minutes=detail["max_hold_minutes"])
                    detail["deadline"] = (datetime.fromisoformat(trade["entry_time"])
                                          + hold).isoformat(timespec="seconds")
                elif trade.get("invalid"):
                    trade["stale"] = True
                return self._json(detail)
            if url.path == "/api/backtest":
                state = app.load_state()
                result = state.get("backtest")
                for g in ((result or {}).get("groups") or {}).values():
                    if g.get("combo"):
                        g["combo_text"] = service.combo_text(g["combo"])
                return self._json({
                    "coverage": service.coverage(conn), "result": result,
                    "match": service.rules_match(cfg, result),
                    "economics": service.economics(cfg), "has_keys": has_keys(),
                    "backfill": app.backfill_task.snapshot(),
                    "backtest": app.backtest_task.snapshot(), "demo": app.demo,
                })
        finally:
            conn.close()
        raise ApiError(404, "없는 주소예요")

    # ---- POST ----
    def do_POST(self) -> None:
        self._run(self._post)

    def _post(self) -> None:
        if self.headers.get("X-Tradebot") != "1":
            raise ApiError(403, "허용되지 않은 요청이에요")
        url = urlparse(self.path)
        body = self._body()
        app = self.app
        if url.path == "/api/login":
            if not self._remote():
                return self._json({"ok": True})
            token, reason = self.access.login(self._client(), str(body.get("code", "")))
            if token is None:
                raise ApiError(403, reason)
            cookie = (f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; "
                      f"Max-Age={SESSION_SECONDS}")
            return self._json({"ok": True}, headers={"Set-Cookie": cookie})
        if not self._signed_in():
            raise ApiError(401, "접속 코드를 먼저 넣어 주세요")
        if url.path == "/api/notify/save":
            if self._remote():      # 토큰·주제 이름이 와이파이로 오가지 않게 한다
                raise ApiError(403, "알림 설정은 컴퓨터에서만 바꿀 수 있어요")
            return self._json(self._save_notify(body))
        if url.path == "/api/notify/test":
            return self._json(self._test_notify())
        if url.path == "/api/phone/outside":
            if self._remote():
                raise ApiError(403, "컴퓨터에서만 바꿀 수 있어요")
            if not self.access.phone:
                raise ApiError(400, "먼저 tradebot ui --phone 으로 켜 주세요")
            save_env_values({OUTSIDE_ENV: normalize_outside(str(body.get("url", "")))})
            return self._json({"outside": self._phone_info()["outside"]})
        if url.path == "/api/phone/revoke":
            if self._remote():
                raise ApiError(403, "컴퓨터에서만 할 수 있어요")
            return self._json({"revoked": self.access.revoke_all()})
        if url.path == "/api/watch/start":
            return self._json({"started": app.start_watch()})
        if url.path == "/api/watch/stop":
            app.stop_watch()
            return self._json({"ok": True})
        if url.path == "/api/auth/check":
            return self._json(app.check_connection())
        if url.path == "/api/credentials":
            if self._remote():      # 암호화되지 않은 와이파이로 키가 오가지 않게 한다
                raise ApiError(403, "키는 컴퓨터에서만 넣을 수 있어요")
            cid = str(body.get("client_id", "")).strip()
            secret = str(body.get("client_secret", "")).strip()
            if not cid or not secret or len(cid) > 200 or len(secret) > 200 \
                    or any(c in cid + secret for c in "\r\n\x00"):
                raise ApiError(400, "키 두 개를 모두 정확히 넣어 주세요")
            if app.demo:
                raise ApiError(400, "데모에서는 키를 저장하지 않아요")
            save_credentials(cid, secret)
            return self._json(app.check_connection())
        if url.path == "/api/settings":
            confirmed = body.pop("confirm", False) is True
            plan = service.settings_plan(body, service.read_settings(AppConfig.load()),
                                         service.read_settings(AppConfig.load(local=False)))
            start = next_weekday(today_kst())
            if plan["later"]:
                # 한도를 넓히는 변경: 이 컴퓨터에서만, 들고 있는 것이 없을 때, 한 번 더 확인한 뒤,
                # 다음 거래일부터 적용한다.
                if self._remote():
                    raise ApiError(403, "한도를 넓히는 변경은 컴퓨터에서만 할 수 있어요")
                if app.live_positions():
                    raise ApiError(409, "연습 매매를 들고 있는 동안에는 한도를 넓힐 수 없어요")
                if not confirmed:
                    labels = [service.SETTING_LABELS[n] for n in plan["later_fields"]]
                    return self._json({"needs_confirm": True, "fields": labels,
                                       "from": start.isoformat()})
            if plan["now"] or plan["later"]:
                save_local_overrides(plan["now"], plan["later"], start)
            return self._json({"values": service.read_settings(AppConfig.load()),
                               "pending": service.pending_settings(),
                               "economics": service.economics(AppConfig.load())})
        if url.path == "/api/backtest/apply":
            # 과거로 시험을 통과한 조합을 연습 설정으로 옮긴다 (사람이 확인한 뒤에만, 통째로).
            groups = (app.load_state().get("backtest") or {}).get("groups") or {}
            g = groups.get(str(body.get("group", "")))
            if not g or not g.get("passed") or not g.get("combo"):
                raise ApiError(400, "통과한 규칙이 없어요. 먼저 과거로 시험해 주세요")
            if body.get("confirm") is not True:
                raise ApiError(400, "확인이 필요해요")
            cfg = AppConfig.load()
            if str(body.get("group")) in service.verdict_match(
                    cfg, {"groups": groups})["stale"]:
                raise ApiError(409, "시험한 뒤에 다른 설정이 바뀌었어요. "
                                    "과거로 시험을 다시 해 주세요")
            plan = service.combo_plan(cfg, g["combo"])
            start = next_weekday(today_kst())
            if plan["later"]:
                if self._remote():
                    raise ApiError(403, "손절이 넓어지는 변경은 컴퓨터에서만 할 수 있어요")
                if app.live_positions():
                    raise ApiError(409, "연습 매매를 들고 있는 동안에는 손절을 넓힐 수 없어요")
                save_local_overrides({}, plan["patch"], start)
            else:
                save_local_overrides(plan["patch"])
            return self._json({"applied": not plan["later"],
                               "from": start.isoformat() if plan["later"] else None,
                               "match": service.rules_match(AppConfig.load(),
                                                            app.load_state().get("backtest"))})
        if url.path == "/api/settings/pending/cancel":
            cancel_pending()
            return self._json({"pending": service.pending_settings()})
        if url.path == "/api/favorites/add":
            added = favorites.add(str(body.get("market", "KR")), str(body.get("code", "")),
                                  str(body.get("name", "")))
            if not added:
                raise ApiError(409, "이미 있는 종목이에요")
            return self._json({"symbols": favorites.load()["symbols"]})
        if url.path == "/api/favorites/remove":
            favorites.remove(str(body.get("market", "")), str(body.get("code", "")))
            return self._json({"symbols": favorites.load()["symbols"]})
        if url.path == "/api/favorites/toggle":
            favorites.set_enabled(str(body.get("market", "")), str(body.get("code", "")),
                                  bool(body.get("enabled")))
            return self._json({"symbols": favorites.load()["symbols"]})
        if url.path == "/api/backfill/run":
            if app.demo:
                raise ApiError(400, "데모에서는 실제 기록을 받지 않아요")
            return self._json({"started": app.start_backfill()})
        if url.path == "/api/backtest/run":
            return self._json({"started": app.start_backtest()})
        if url.path == "/api/slow/check":
            return self._json({"started": app.start_slow_check()})
        if url.path == "/api/slow/size":
            # 크기와 약속은 컴퓨터에서만 바꾼다 (휴대폰에서는 보기와 "했어요"만).
            if self._remote():
                raise ApiError(403, "크기는 컴퓨터에서만 바꿀 수 있어요")
            return self._json(self._slow_size(body))
        if url.path in ("/api/slow/read", "/api/slow/mode"):
            conn = app.db()
            try:
                if url.path == "/api/slow/read":
                    slow_runner.mark_set(conn, "read_history", today_kst().isoformat())
                else:
                    # 연습인지 직접 하는지는 컴퓨터에서만 바꾼다.
                    if self._remote():
                        raise ApiError(403, "컴퓨터에서만 바꿀 수 있어요")
                    new_mode = str(body.get("mode", ""))
                    if new_mode not in ("practice", "real"):
                        raise ApiError(400, "practice 또는 real 이어야 해요")
                    # 연습과 직접의 기록은 섞지 않는다. 대기 중이던 일은 거두고 다시 점검한다.
                    if slow_runner.set_mode(conn, new_mode, today_kst()):
                        app.start_slow_check()
                return self._json({"mode": slow_runner.mode(conn)})
            finally:
                conn.close()
        if url.path == "/api/slow/task":
            conn = app.db()
            try:
                task_id, status = int(_number(body.get("id"), "id")), str(body.get("status", ""))
                if status == "reopen":       # '안 했어요'로 적은 일을 다시 할 일로
                    task = slow_ledger.reopen(conn, SlowConfig.load(), task_id)
                else:
                    task = slow_ledger.mark(conn, task_id, status, today_kst(),
                                            _optional(body.get("price")),
                                            _optional(body.get("qty")))
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None
            finally:
                conn.close()
            return self._json({"id": task.id, "status": task.status})
        raise ApiError(404, "없는 주소예요")

    def _slow_size(self, body: dict[str, Any]) -> dict[str, Any]:
        cfg = SlowConfig.load()
        if not cfg.pairs:
            raise ApiError(400, "config/slow.yaml 에 점검할 종목 짝(pairs)이 없어요")
        conn = self.app.db()
        day = slow_calendar.slow_day()
        try:
            worst = slow_sizing.worst_case(conn, cfg, cfg.pairs[0])
            weight = body.get("trend_weight")
            before = slow_sizing.current(conn, day)
            c = slow_sizing.commit(
                conn, worst, day, total=_number(body.get("total"), "전체 금액"),
                max_loss=_number(body.get("max_loss"), "견딜 손실"),
                trend_weight=None if weight in (None, "") else _number(weight, "추세 비중"),
                panic_weight=_number(body.get("panic_weight") or 0, "공포 주간 비중"),
                pledge=str(body.get("pledge", "")),
                drawdown=slow_runner.drawdown_now(conn, cfg, day),
                block_below=slow_runner.DRAWDOWN_BLOCK)
            notes = slow_runner.size_changed(conn, cfg, before, c, day)
        except slow_sizing.SizingError as exc:
            raise ApiError(400, str(exc)) from None
        finally:
            conn.close()
        return {"from": c.effective_from.isoformat(), "applied": c.effective_from <= day,
                "notes": notes,
                "trend_weight": c.trend_weight}


def make_server(app: UiApp, port: int = 8765, phone: bool = False) -> ThreadingHTTPServer:
    """phone=True 면 같은 와이파이의 기기도 접속할 수 있게 모든 주소에서 듣는다 (접속 코드 필요)."""
    store = app.state_dir / "ui_sessions.json" if phone and not app.demo else None
    handler = type("BoundHandler", (Handler,), {"app": app, "access": Access(phone, store=store)})
    httpd = ThreadingHTTPServer(("0.0.0.0" if phone else "127.0.0.1", port), handler)
    httpd.daemon_threads = True
    app.phone_port = httpd.server_address[1] if phone else None
    return httpd


def serve(app: UiApp, port: int = 8765, ready: threading.Event | None = None,
          phone: bool = False, on_start=None) -> None:
    httpd = make_server(app, port, phone)
    if on_start is not None:
        on_start(httpd.RequestHandlerClass.access)
    if ready is not None:
        ready.set()
    try:
        httpd.serve_forever(poll_interval=0.2)
    finally:
        app.shutdown()
        httpd.server_close()
