-- "천천히" 다시 점검: 할 일에 두 가지를 더 적는다.
--   mode  이 일이 만들어졌을 때 연습이었는지(practice) 직접이었는지(real).
--         연습 때 "했어요"로 적은 것이 직접 하는 기록의 보유로 넘어가지 않게 한다.
--   kind  왜 생긴 일인지. rule = 규칙의 상태 때문에, size = 주머니의 크기를 0 으로 정해서.
-- 같은 날 같은 일이라도 연습과 직접은 따로 만들 수 있어야 하므로, 겹침 금지 조건에 mode 를
-- 넣는다. SQLite 는 조건을 고칠 수 없어서 표를 새로 만들어 옮긴다.
CREATE TABLE slow_tasks_new (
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
    mode        TEXT NOT NULL DEFAULT 'practice',  -- practice / real
    kind        TEXT NOT NULL DEFAULT 'rule',      -- rule / size
    UNIQUE (pair, sleeve, action, signal_day, mode)
);
INSERT INTO slow_tasks_new (id, created_at, pair, sleeve, action, symbol, amount, signal_day,
                            due_day, reason, status, late, done_day, price, qty, note)
    SELECT id, created_at, pair, sleeve, action, symbol, amount, signal_day, due_day, reason,
           status, late, done_day, price, qty, note FROM slow_tasks;
-- 이 줄 전에 만든 일은 그때의 상태(연습/직접)로 적어 둔다.
UPDATE slow_tasks_new SET mode = 'real'
    WHERE EXISTS (SELECT 1 FROM slow_marks WHERE key = 'mode' AND value = 'real');
DROP TABLE slow_tasks;
ALTER TABLE slow_tasks_new RENAME TO slow_tasks;
