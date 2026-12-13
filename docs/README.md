# 문서 인덱스

Puddle Trader CLI 설계·기획·구현 문서 모음.

## 기획 / 제품
- [PRD.md](PRD.md) — 제품 요구사항 정의서 (원본 기획)
- [DECISIONS.md](DECISIONS.md) — 주요 설계 결정과 근거 (ADR 요약)
- [ROADMAP.md](ROADMAP.md) — 버전별 로드맵 (v0.1~v0.5)
- [PROFIT_PLAN.md](PROFIT_PLAN.md) — 최신화 분석 + 비용 구조 + 백테스트 우선 수익화 플랜 (2026-11)
- [SLOW_MODE.md](SLOW_MODE.md) — 하루 한 번 종가로 두 신호를 점검해 알리고, 주문은 사람이 하는 방식의 설계. 1~3단계(규칙 계산, 크기 정하기, 할 일, 알림, 화면, 따라가기 기록, 규칙 대조, 자동 점검)까지 구현됨. 계좌 보유 대조는 아직 없음
- [STRATEGY_REVIEW.md](STRATEGY_REVIEW.md) — 전략 재검토 (2026-12): 실제 가격으로 돌린 네 가지 시험의 결과와, 공개 근거에 비춘 로직·알고리즘·설계 변경안
- [IMPROVEMENT_PLAN.md](IMPROVEMENT_PLAN.md) — 성공한 자동매매 사례 조사에 바탕한 성능·사용성 개선 기획 (2026-11). 근거 노트는 `research_notes/`

## 설계
- [ARCHITECTURE.md](ARCHITECTURE.md) — 계층 구조, 데이터 흐름, 모듈 매핑
- [STRATEGY.md](STRATEGY.md) — Puddle Rebound 전략 명세 (C1~C10, 청산, 라벨)
- [LEARNING_SYSTEM.md](LEARNING_SYSTEM.md) — 자기개선 학습 루프 (축적→학습→확률개선→승격)
- [DATA_MODEL.md](DATA_MODEL.md) — SQLite 스키마와 사용 규칙

## API
- [API_NOTES.md](API_NOTES.md) — 토스 OpenAPI v1.1.1 검증 결과 (PRD 대비 수정점)
- [API_REFERENCE.md](API_REFERENCE.md) — 엔드포인트 빠른 참조
- [LATENCY.md](LATENCY.md) — 속도·지연 검증: 측정 방법, 결과, 남은 실측 항목

## 구현/운영
- [SETUP.md](SETUP.md) — 개발 환경 설정 가이드
- [UI.md](UI.md) — 화면(로컬 웹): 설계 원칙, 화면별 내용, API, 보호 장치
- [SAFETY.md](SAFETY.md) — 안전장치: 하루 한도, 재시작 복구, 시장 상태 가드, 설정 보호
- [VERDICT.md](VERDICT.md) — 판정: 과거로 시험의 통과 조건, 통과한 규칙으로 연습하기, 실시간과의 대조
- [SHADOW.md](SHADOW.md) — 그림자 추적: 사지 않은 신호와 다른 목표·손절 조합의 가상 기록 (판정에는 쓰지 않음)
- [AUTO_SESSIONS.md](AUTO_SESSIONS.md) — 무인 자동 운영 설계: 미국장·국내장, 세션 스케줄러, 실제 주문 단계의 조건 (설계만, 미구현)
- [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) — Phase별 구현 체크리스트
- [../CONTRIBUTING.md](../CONTRIBUTING.md) — 개발 컨벤션

## 읽는 순서 (메인 PC에서 구현 시작 시)
1. SETUP.md 로 환경 구성 + `tradebot auth test`
2. ARCHITECTURE.md 로 전체 그림 파악
3. IMPLEMENTATION_PLAN.md Phase 1 부터 착수
4. 작업 중 STRATEGY.md / API_REFERENCE.md / DATA_MODEL.md 참조
