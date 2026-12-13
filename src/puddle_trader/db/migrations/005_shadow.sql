-- 그림자 추적: 신호가 날 때마다(사지 않은 신호 포함) 여러 목표·손절 조합으로 샀다면 어떻게
-- 끝났을지를 1분봉으로 계산해 쌓는다. 연습 매매(paper_trades)와는 따로 센다.
CREATE TABLE IF NOT EXISTS shadow_trades (
    id           TEXT PRIMARY KEY,
    signal_id    TEXT REFERENCES signals(id),
    symbol_id    TEXT NOT NULL REFERENCES symbols(id),
    reason       TEXT NOT NULL,          -- entered / daily_cap / cooldown / halted 사유 / warning ...
    tp_rate      REAL NOT NULL,
    sl_rate      REAL NOT NULL,
    entry_time   TEXT NOT NULL,
    entry_price  REAL NOT NULL,
    tp_price     REAL NOT NULL,
    sl_price     REAL NOT NULL,
    end_time     TEXT NOT NULL,          -- 보유 시간이 끝나는 시각 (또는 장 마감)
    exit_time    TEXT,
    exit_price   REAL,
    result       TEXT,                   -- WIN / LOSS / TIMEOUT / WEAK_WIN / INVALID
    pnl_rate     REAL,
    config_hash  TEXT                    -- 신호를 고르는 규칙의 지문
);
CREATE INDEX IF NOT EXISTS idx_shadow_open ON shadow_trades(exit_time);
