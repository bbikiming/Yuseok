-- 과거로 시험이 같은 검증 구간(표본 외)을 몇 가지 규칙으로 봤는지 기록한다.
-- 같은 구간을 여러 번 볼수록 우연히 통과할 가능성이 커지므로, 본 횟수만큼 기준을 높인다.
CREATE TABLE IF NOT EXISTS verdict_looks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL DEFAULT (datetime('now')),
    grp         TEXT NOT NULL,           -- STOCK / ETF
    oos_first   TEXT NOT NULL,
    oos_last    TEXT NOT NULL,
    rules_hash  TEXT NOT NULL,           -- 시험한 규칙 묶음(탐지·청산·한도·비용·그리드)의 지문
    passed      INTEGER,
    UNIQUE (grp, oos_first, oos_last, rules_hash)
);
