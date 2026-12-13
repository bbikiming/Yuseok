"""한 번만 해야 하는 일의 표시와 사람이 정한 상태 (`slow_marks`)."""
from __future__ import annotations

import sqlite3
from datetime import date

PRACTICE, REAL = "practice", "real"


def get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM slow_marks WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def put(conn: sqlite3.Connection, key: str, value: str = "") -> bool:
    """처음 적는 것이면 True. 이미 있으면 값만 바꾸고 False."""
    first = get(conn, key) is None
    conn.execute("INSERT INTO slow_marks(key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
    conn.commit()
    return first


def mode(conn: sqlite3.Connection) -> str:
    """practice(연습으로 따라가기) 또는 real(직접 주문하며 따라가기). 기본은 연습."""
    return REAL if get(conn, "mode") == REAL else PRACTICE


def mode_day(conn: sqlite3.Connection) -> date | None:
    """연습과 직접을 마지막으로 바꾼 날. 따라가기 기록은 그날부터 새로 센다."""
    value = get(conn, "mode_day")
    return date.fromisoformat(value) if value else None


def set_mode(conn: sqlite3.Connection, new: str, today: date) -> bool:
    """연습 ↔ 직접을 바꾼다. 바뀌었으면 True.

    두 기록은 섞이지 않는다. 연습 때 '했어요'로 적은 것은 직접 하는 기록의 보유가 아니다.
    대기 중이던 일은 거두고, 다음 점검에서 새 기록에 맞춰 다시 만든다.
    """
    if new not in (PRACTICE, REAL):
        raise ValueError("practice 또는 real 이어야 해요")
    if mode(conn) == new:
        return False
    conn.execute("UPDATE slow_tasks SET status = 'superseded', note = ? WHERE status = 'pending'",
                 ("연습과 직접을 바꿔서 거뒀어요. 다음 점검에서 다시 만듭니다",))
    put(conn, "mode", new)
    put(conn, "mode_day", today.isoformat())
    return True
