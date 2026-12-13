-- 하루 한 번 점검하는 방식 ("천천히", docs/SLOW_MODE.md).
-- 일별 가격. 배당·분할을 반영한 수정 종가로 판단하므로, 토스의 일봉(candles)과 따로 둔다.
CREATE TABLE IF NOT EXISTS slow_prices (
    symbol      TEXT NOT NULL,
    day         TEXT NOT NULL,           -- 그 시장의 날짜 (YYYY-MM-DD)
    close       REAL NOT NULL,
    adj_close   REAL NOT NULL,           -- 배당·분할 반영. 판단은 이 값으로 한다
    source      TEXT NOT NULL,
    fetched_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (symbol, day)
);

-- 그날 종가로 계산한 규칙의 상태. 하루에 규칙·종목 짝마다 한 줄 (다시 돌려도 덮어쓰지 않는다).
CREATE TABLE IF NOT EXISTS slow_signals (
    day         TEXT NOT NULL,
    rule        TEXT NOT NULL,           -- trend / panic_week
    pair        TEXT NOT NULL,           -- config/slow.yaml 의 pairs[].name
    state       TEXT NOT NULL,           -- trend: hold / cash, panic_week: signal / none
    detail_json TEXT NOT NULL,           -- 계산에 쓴 값 (종가, 평균, 한 주 수익률, 경계값, 공포 지수)
    rules_hash  TEXT NOT NULL,           -- 규칙 숫자의 지문
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (day, rule, pair, rules_hash)
);
