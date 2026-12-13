-- "천천히" 3단계: 한 번만 해야 하는 일의 표시와 사람이 정한 상태를 적어 둔다.
--   mode            practice(연습으로 따라가기) / real(직접 주문하며 따라가기)
--   read_history    지난 성적표를 읽었다고 누른 날
--   loss_limit:<약속 번호>   견딜 손실에 닿았다고 알린 날 (약속마다 한 번만 알린다)
--   audit:<날짜>:<규칙>      다시 계산한 값이 기록과 달랐다고 알린 날
CREATE TABLE IF NOT EXISTS slow_marks (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    at    TEXT NOT NULL DEFAULT (datetime('now'))
);
