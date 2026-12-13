-- "천천히" 2단계: 크기에 대한 약속과 할 일 (docs/SLOW_MODE.md 3절, 4절).

-- 처음에 정하는 크기. 바꿀 때마다 한 줄씩 쌓인다 (지난 약속을 지우지 않는다).
CREATE TABLE IF NOT EXISTS slow_commitments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    effective_from TEXT NOT NULL,        -- 이 날부터 적용 (늘리는 변경은 다음 거래일)
    total_amount   REAL NOT NULL,        -- 이 방식에 쓰는 전체 금액 (원)
    max_loss       REAL NOT NULL,        -- 견딜 수 있는 가장 큰 손실 (원)
    trend_weight   REAL NOT NULL,        -- 추세 주머니가 전체에서 차지하는 비중 (0~1)
    panic_weight   REAL NOT NULL,        -- 공포 주간 주머니의 비중 (0 = 끔)
    pledge         TEXT NOT NULL DEFAULT ''   -- 자기 말로 적은 약속 한 줄
);

-- 사람이 해야 하는 일. 프로그램은 만들고 알릴 뿐, 주문을 넣지 않는다.
CREATE TABLE IF NOT EXISTS slow_tasks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    pair        TEXT NOT NULL,
    sleeve      TEXT NOT NULL,           -- trend / panic
    action      TEXT NOT NULL,           -- buy / sell
    symbol      TEXT NOT NULL,
    amount      REAL,                    -- 살 금액 (원). 파는 것은 NULL = 전부
    signal_day  TEXT NOT NULL,           -- 이 일을 만든 종가의 날짜
    due_day     TEXT NOT NULL,           -- 해야 하는 날 (그 시장의 다음 거래일)
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending / done / skipped / superseded / expired
    late        INTEGER NOT NULL DEFAULT 0,        -- 정해진 날보다 늦게 만들어졌다
    done_day    TEXT,
    price       REAL,
    qty         REAL,
    note        TEXT NOT NULL DEFAULT '',
    UNIQUE (pair, sleeve, action, signal_day)
);
