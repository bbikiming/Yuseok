"""설정 로딩: YAML 설정 + .env 자격증명."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

CONFIG_DIR = Path(os.environ.get("TRADEBOT_CONFIG_DIR", "config"))


LOCAL_OVERRIDES = "local.yaml"
"""화면(UI)에서 바꾼 설정을 담는 파일. strategy.yaml / risk.yaml 은 주석을 살리기 위해
건드리지 않고, 여기 적힌 값만 그 위에 덮어쓴다. 형식: {strategy: {...}, risk: {...}}

한도를 넓히는 변경은 바로 적용하지 않고 `pending: [{from: "YYYY-MM-DD", patch: {...}}]` 에
두었다가 그 날짜부터 적용한다 (손실 중에 한도를 넓히는 것을 막기 위해서다)."""

_KST = timezone(timedelta(hours=9))


def today_kst() -> date:
    return datetime.now(_KST).date()


def next_weekday(day: date) -> date:
    """day 다음의 첫 평일 (공휴일은 따지지 않는다. 더 늦게 적용될 뿐 일찍 적용되지는 않는다)."""
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


def _load_yaml(name: str) -> dict[str, Any]:
    path = CONFIG_DIR / name
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """patch 의 값으로 base 를 덮어쓴 새 dict (중첩 dict 는 재귀적으로 합친다)."""
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _without(tree: dict[str, Any], paths: dict[str, Any]) -> dict[str, Any]:
    """tree 에서 paths 에 있는 잎(leaf)들을 뺀 새 dict. 비게 된 가지는 지운다."""
    out: dict[str, Any] = {}
    for key, value in tree.items():
        if key not in paths:
            out[key] = value
        elif isinstance(value, dict) and isinstance(paths[key], dict):
            rest = _without(value, paths[key])
            if rest:
                out[key] = rest
    return out


def _split_local(local: dict[str, Any], today: date) -> tuple[dict[str, Any], list[dict]]:
    """(지금 적용되는 값, 아직 기다리는 변경들). 날짜가 된 변경은 적용되는 값에 합친다."""
    active = {k: v for k, v in local.items() if k in ("strategy", "risk") and isinstance(v, dict)}
    waiting = []
    items = [x for x in local.get("pending") or []
             if isinstance(x, dict) and isinstance(x.get("patch"), dict) and x.get("from")]
    for item in sorted(items, key=lambda x: str(x["from"])):
        if str(item["from"]) <= today.isoformat():
            active = deep_merge(active, item["patch"])
        else:
            waiting.append({"from": str(item["from"]), "patch": item["patch"]})
    return active, waiting


def _write_local(active: dict[str, Any], waiting: list[dict]) -> None:
    data: dict[str, Any] = dict(active)
    if waiting:
        data["pending"] = waiting
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (CONFIG_DIR / LOCAL_OVERRIDES).write_text(
        "# 화면에서 바꾼 설정 (자동 생성). 지우면 기본값으로 돌아갑니다.\n"
        + yaml.safe_dump(data, allow_unicode=True, sort_keys=True),
        encoding="utf-8",
    )


def save_local_overrides(patch: dict[str, Any], later: dict[str, Any] | None = None,
                         later_from: date | None = None, today: date | None = None) -> None:
    """local.yaml 에 저장한다. patch 는 바로, later 는 later_from 날짜부터 적용된다.

    같은 항목에 기다리는 변경이 있었다면 지운다 (새로 정한 값이 우선한다).
    """
    today = today or today_kst()
    active, waiting = _split_local(_load_yaml(LOCAL_OVERRIDES), today)
    touched = deep_merge(patch, later or {})
    waiting = [{"from": w["from"], "patch": rest} for w in waiting
               if (rest := _without(w["patch"], touched))]
    active = deep_merge(active, patch)
    if later:
        waiting.append({"from": (later_from or next_weekday(today)).isoformat(), "patch": later})
    _write_local(active, waiting)


def pending_overrides(today: date | None = None) -> list[dict]:
    """아직 적용되지 않은 변경들: [{from, patch}]"""
    return _split_local(_load_yaml(LOCAL_OVERRIDES), today or today_kst())[1]


def cancel_pending(today: date | None = None) -> None:
    """기다리는 변경을 모두 취소한다."""
    active, _ = _split_local(_load_yaml(LOCAL_OVERRIDES), today or today_kst())
    _write_local(active, [])


def _load_env() -> None:
    """.env 읽기. 화면이 키를 저장하는 곳(실행 폴더)을 먼저 보고, 없으면 위쪽 폴더에서 찾는다."""
    if Path(".env").exists():
        load_dotenv(Path(".env"))
    else:
        load_dotenv()


def credentials_present() -> bool:
    _load_env()
    return bool(os.environ.get("TOSS_CLIENT_ID")) and bool(os.environ.get("TOSS_CLIENT_SECRET"))


def save_env_values(values: dict[str, str], env_path: str | Path = ".env") -> None:
    """값들을 .env 에 저장한다 (다른 줄은 보존, 권한 600). 값은 어디에도 출력하지 않는다.

    빈 문자열을 주면 그 항목을 지운다. 줄바꿈이 든 값은 받지 않는다.
    """
    for key, value in values.items():
        if any(c in value for c in "\r\n\x00") or not key.replace("_", "").isalnum():
            raise ValueError("저장할 수 없는 값이에요")
    path = Path(env_path)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [ln for ln in lines if not ln.startswith(tuple(f"{k}=" for k in values))]
    lines += [f"{k}={v}" for k, v in values.items() if v != ""]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)
    for key, value in values.items():
        if value == "":
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def save_credentials(client_id: str, client_secret: str, env_path: str | Path = ".env") -> None:
    """API 키를 .env 에 저장한다."""
    save_env_values({"TOSS_CLIENT_ID": client_id, "TOSS_CLIENT_SECRET": client_secret}, env_path)


def load_env() -> None:
    """.env 를 읽어 환경 변수로 올린다 (이미 있는 값은 그대로)."""
    _load_env()


@dataclass
class Credentials:
    client_id: str
    client_secret: str
    account_seq: int | None = None

    @classmethod
    def from_env(cls) -> Credentials:
        _load_env()
        client_id = os.environ.get("TOSS_CLIENT_ID", "")
        client_secret = os.environ.get("TOSS_CLIENT_SECRET", "")
        if not client_id or not client_secret:
            raise RuntimeError(
                "TOSS_CLIENT_ID / TOSS_CLIENT_SECRET 가 설정되지 않았습니다. "
                ".env 파일을 확인하세요 (.env.example 참고)."
            )
        seq = os.environ.get("TOSS_ACCOUNT_SEQ")
        return cls(client_id, client_secret, int(seq) if seq else None)


@dataclass
class AppConfig:
    app: dict[str, Any] = field(default_factory=dict)
    api: dict[str, Any] = field(default_factory=dict)
    logging: dict[str, Any] = field(default_factory=dict)
    strategy: dict[str, Any] = field(default_factory=dict)
    risk: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, local: bool = True, today: date | None = None) -> AppConfig:
        """local=False 면 화면에서 바꾼 값을 빼고 기본 설정 파일만 읽는다."""
        app_yaml = _load_yaml("app.yaml")
        overrides, _ = (_split_local(_load_yaml(LOCAL_OVERRIDES), today or today_kst())
                        if local else ({}, []))
        return cls(
            app=app_yaml.get("app", {}),
            api=app_yaml.get("api", {}),
            logging=app_yaml.get("logging", {}),
            strategy=deep_merge(_load_yaml("strategy.yaml"), overrides.get("strategy") or {}),
            risk=deep_merge(_load_yaml("risk.yaml"), overrides.get("risk") or {}),
        )
