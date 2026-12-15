# Ninety-Nine OS v2.2 Master Architecture Specification

> **문서 목적 (아키텍처 기준 헌법)**:
> 본 문서는 **Ninety-Nine OS v2.2+** (`1bff847` / PR-84 기준)의 단일 아키텍처 기준서다.
> 모든 PR 작성 시 **레이어 의존성 규칙, SQLite WAL 트랜잭션 규약, 정수형 금액 단위, 다미네 21:00 마감 락아웃 보호, HUD 무-SQL 원칙**을 엄격히 준수한다.

---

## 1. 실행 환경 및 운영 구조 전제

### 1.1 타깃 로컬 머신 스펙 및 멀티스토어 고정
- **CPU**: AMD Ryzen 5 7500F (6 Cores / 12 Threads)
- **RAM**: 32GB DDR5
- **GPU**: **NVIDIA RTX 5060 Ti 16GB VRAM** (`sm_120`, PyTorch `cu128` 이상)
- **운영 스토어 (2개 고정, 프로세스 내 격리)**:
  - **나인티나인**: `D:\OS\data`
  - **다미네옷가게**: `D:\OS\data_damine` (`plain_description=True`, `force_disable_watermark=True` 강제)

### 1.2 시스템 설계 5대 절대 원칙
1. **단일 진실 공급원(SSOT)**: 분산 JSON 파일을 사용하지 않는다. 모든 재고·리스팅·회전 상태·판매·예산 기록은 `SQLite (WAL 모드, 마이그레이션 21개)` 단일 원장과 불변 `sku_events` 테이블에 원자적으로 기록한다.
2. **로컬 GPU 1차 오프로딩 (`$0` API 우선)**: 샷 분류(`SigLIP`), 라벨/케어라벨 `OCR`, 유사 검색(`Visual RAG`), 스튜디오 누끼(`BiRefNet` + 자연 그림자)는 로컬 16GB VRAM에서 처리하고 OpenRouter 주간 `$10` 예산은 고난도 추론에만 집중한다.
3. **자율 톱니바퀴 엔진 (`AutonomousClockworkEngine`)**: 스토어별 독립 백그라운드 루프로 밴드 증분 스캔·교차 매칭·번장 자동 숨김·번장 판매완료 증분 동기화·수정 미반영 자동 푸시·유예 정리를 자율 실행한다. 단, **다미네 21:00 마감 / 21:30 열기 락아웃 구간(`20:57:30~21:01:30`, `21:27:30~21:31:30`)**에는 절대 우선권을 보장한다.
4. **Fail-Closed & 단계적 정리 원칙**: 즉시 교차 채널 판매 정리 시 번개장터 원격 삭제는 금지하며 숨김(`hidden=True`)만 수행한다. 단, **밴드 판매 확정 후 7일 유예 기간이 경과한 상품**에 한해 자율 유예 정리(`cleanup_band_sold_bunjang_after_grace`)가 번개장터 원격 삭제를 수행한다. 밴드 게시글은 댓글 0개(또는 예약글)만 삭제하고, 댓글 1개 이상이면 임의 삭제 없이 이중판매 경고 태그로 분리한다.
5. **HUD–DB 완전 절연 (Zero Raw SQL in HUD)**: `src/nnos/hud/` 계층(Views 및 ViewModels 모두 포함)은 `sqlite3`를 직접 import하거나 raw SQL을 실행하지 않는다. 모든 조회·집계는 `src/nnos/ledger/` 리포지토리와 `src/nnos/services/`를 경유한다.

---

## 2. 디렉터리 구조 및 레이어 의존성 규칙 (Strict DAG)

### 2.1 디렉터리 레이아웃 (`src/nnos`)
```text
ninety-nine-os/
├── ARCHITECTURE.md                      # 본 아키텍처 기준 문서 (v2.2+)
├── SPEC.md                              # 번개장터 상품화/등록 운영 정본
├── pyproject.toml
├── assets/                              # 번들 자산 (카테고리 JSON, DOM 기준값 등)
├── src/nnos/
│   ├── config/                          # [Layer 0.5] 경로 정책 및 모델 캐시 분리
│   ├── domain/                          # [Layer 0] 외부 I/O 의존성 0 순수 도메인 계층
│   │   ├── enums.py, entities.py, state_machine.py
│   │   ├── uid.py, normalization.py, categories.py, pricing.py
│   │   └── band_eligibility.py, band_rotation_planner.py
│   ├── ledger/                          # [Layer 1] SQLite WAL SSOT 원장 & 읽기/쓰기 리포지토리
│   │   ├── connection.py, unit_of_work.py, backup_service.py
│   │   ├── migrations/001~021_*.sql     # 21개 WAL 마이그레이션
│   │   ├── sku_repo.py, listing_repo.py, outbox_repo.py, checkpoint_repo.py
│   │   ├── band_ledger_repo.py, band_rotation_repo.py, inventory_matrix_repo.py
│   │   ├── dashboard_telemetry_repo.py  # 대시보드/허브 공용 읽기 전용 텔레메트리 쿼리
│   │   └── mission_control_repo.py      # 관제탑 스냅샷 읽기 전용 리포지토리
│   ├── budget/                          # [Layer 1] 주간 $10 ($5 intake / $5 ops) 예산 통제기
│   ├── gpu/                             # [Layer 1.5] RTX 5060 Ti 16GB 로컬 GPU 워커
│   ├── intelligence/                    # [Layer 2] 3단 폭포수 AI · 교차 링커 · 시세/문구 어댑터
│   ├── lifecycle/ & media/              # [Layer 2] 콜드 아카이빙 · 미디어 처리
│   ├── transports/                      # [Layer 2] WebCDP (Sleep-Heal) · REST · MobileADB 슬롯
│   ├── channels/                        # [Layer 3] Bunjang · Band (shell_band) · Storefront(Tier 0) · Fruits
│   ├── services/                        # [Layer 3.5] 도메인 오케스트레이션 서비스 (bunjang/*, cashflow_*, band_*, sales_*)
│   ├── orchestrator/                    # [Layer 4] AutonomousClockworkEngine · SessionCoordinator · CrossChannelLock
│   ├── hub/                             # [Layer 4.5] Zero-Qt HTTP JSON + SSE 서버 · 이벤트 버스 (모바일 관제 웹 기반)
│   └── hud/                             # [Layer 5] PyQt6 데스크톱 관제탑 (아코디언 사이드바 · 전용 작업실 · 미니 HUD)
└── tests/
    ├── unit/
    ├── integration/
    └── contract/
```

### 2.2 레이어 참조 금지 규칙 (필수 준수)
- `domain` 계층은 표준 라이브러리 외 외부 패키지(`sqlite3`, `playwright`, `PyQt6`, 네트워크 모듈)를 import할 수 없다.
- `channels/*` 어댑터끼리는 서로 절대 import하지 않는다. 크로스-채널 동기화는 `ledger.unit_of_work`, `services`, `orchestrator`만 수행한다.
- `hub/` 계층은 `PyQt6` 및 `nnos.hud`를 절대 import하지 않는다 (Zero-Qt 보장).
- `hud/` 계층은 `sqlite3` 및 raw SQL 쿼리를 직접 작성하지 않는다.
- 모든 OpenRouter HTTP 호출은 `BudgetGovernor.ExecutionLease` 획득 상태에서만 실행한다.

---

## 3. 데이터 및 상태머신 불변 규약

### 3.1 SKU 생명주기 상태머신 (`SkuState`)
`SOURCED → PHOTOGRAPHED → ANALYZED → LISTED → ROTATING → SOLD | LIQUIDATED`

- **크로스-채널 재고 잠금 원자성**: 한 채널에서 `SOLD` 감지 시 단일 `BEGIN IMMEDIATE` 트랜잭션 안에서 `skus.state = 'SOLD'`, `lock_version` 증가, 타 채널 `DELIST_QUEUED` 전환, `outbox_jobs` 적재, 불변 `sku_events` 기록을 원자적으로 수행한다.
- **노쇼(미입금)·반품 복구**: 공식 원장 복구 서비스를 통해서만 판매 취소·재입고 및 번장 재노출을 수행한다.

### 3.2 금액 및 비용 정수화 규약
- **상품 원가·노출가·낙찰가**: 대한민국 원화 `INTEGER` (`KRW`)만 사용.
- **OpenRouter API 예산**: `$1.00 = 1,000,000 micro_usd` (`INTEGER`), `intake` / `ops` 각 주간 `$5.00` 한도(`80%` `DEGRADED_80`, `100%` `BLOCKED_100`).

### 3.3 SQLite WAL 트랜잭션 수칙
1. `sqlite3.connect()`를 직접 호출하지 않고 반드시 `nnos.ledger.connection.LedgerDatabase`를 사용한다.
2. 쓰기 트랜잭션(`LedgerUnitOfWork`) 내부에서 네트워크 요청, Playwright 조작, GPU 추론, `time.sleep()` 등 블로킹 I/O를 절대 수행하지 않는다.
3. `sku_events` 테이블은 append-only이며 `UPDATE`/`DELETE`는 DB 트리거가 즉시 `ABORT` 시킨다.

---

## 4. 완료된 마일스톤 및 현재 집중 로드맵

### 4.1 완료 이력 (PR-1 ~ PR-84)
- **v2.0~v2.1 (Phase 0~7)**: SQLite WAL SSOT 원장(21 마이그레이션), 로컬 GPU + OpenRouter 하이브리드 AI, 3-계층 독립 IA + 좌측 아코디언 사이드바, 채널별 전용 작업실(번장/밴드), 일일 Google Drive DB 백업, 다미네 21:00:00 정각 마감·듀얼 세션·단일 인스턴스 잠금.
- **v2.2 (Phase 8, PR-68~71)**: `ChannelCrossLinker` 정밀 매칭, 잔재 수동 버튼 퇴역, `AutonomousClockworkEngine`, 실시간 이벤트 UI 및 미니 HUD 자율 현황 연동.
- **v2.2+ 고도화 (PR-72~84)**: 대시보드 v3(Bento UI), `ChannelSessionCoordinator`, 서비스/HUD 모놀리스 2차 분해, Tier 0 자사몰 REST 어댑터 코어(`channels/storefront/`), Zero-Qt HTTP JSON + SSE 허브 코어(`src/nnos/hub/`), AI 최적화 엔진, 번장 큐 CDP 복구.

### 4.2 현재 집중 방향 (v2.3: 모바일 관제 및 조작 웹)
- **24시간 미니PC 배포는 시기 미정으로 보류**하고, 현재 메인 PC에서 구동 중인 OS의 `src/nnos/hub/` HTTP JSON + SSE 엔진을 확장해 **모바일 관제 및 원격 조작 웹 UI(PWA/반응형 웹)**를 우선 구현한다.
- **선행 기반 (PR-85)**: `hud/viewmodels/` 잔존 raw SQL 59건을 `ledger/`로 완전 이관하고 `hub/daemon.py`의 `hud` 역참조를 제거해, 데스크톱 HUD와 모바일 웹 서버가 동일한 `ledger`/`services` 코어를 공유하도록 확정한다.
- **모바일 관제·조작 웹 핵심 범위 (Phase 9)**:
  1. 메인 PC 데스크톱 OS 기동 시 내장(또는 옵션) HTTP/SSE 서버 활성화 + LAN Wi-Fi / Cloudflare Tunnel 토큰 인증 접속.
  2. 모바일 실시간 관제 화면: 스토어 전환(나인티나인/다미네), 자율 톱니바퀴 상태·게이지, 번장/밴드 일별·월간 매출, 예외 승인함·이중판매 경고 배지.
  3. 모바일 원격 조작 API: 수동 기어 즉시 트리거(번장/밴드 스캔·숨김·수정 푸시), 예외 항목 승인/보류, 다미네 9시 마감 상태 확인·비상 정지.
