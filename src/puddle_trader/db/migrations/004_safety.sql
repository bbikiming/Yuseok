-- 설정 지문: 어떤 설정으로 한 거래인지 남긴다 (설정을 바꾸기 전과 후의 거래가 섞이지 않게).
ALTER TABLE signals ADD COLUMN config_hash TEXT;
ALTER TABLE paper_trades ADD COLUMN config_hash TEXT;
-- 진입할 때 정한 수량. 나중에 1회 금액 설정을 바꿔도 지난 거래의 금액이 달라지지 않는다.
ALTER TABLE paper_trades ADD COLUMN qty INTEGER;
