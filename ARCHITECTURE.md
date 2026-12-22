# Ninety-Nine OS v3.5+ Master Architecture Specification

> **문서 목적 (아키텍처 기준 헌법)**:
> 본 문서는 **Ninety-Nine OS v3.5+** (2-PC 분리 모노레포: `os-main` + `os-server` + `packages/nnos-shared` + `mobile/android-app`)의 단일 아키텍처 기준서다.
> 모든 PR 작성 시 **레이어 의존성 규칙, SQLite WAL 트랜잭션 규약(24 마이그레이션), 정수형 금액 단위(1kg=5,000원 BEP), 다미네 21:00 마감 락아웃 보호, 당일발송 금지 가드레일, Win10/PowerShell 5.1 호환**을 엄격히 준수한다.

---

## 1. 실행 환경 및 운영 구조 전제

### 1.1 2-PC 하이브리드 실행 환경 및 동적 멀티스토어
- **Main PC (`os-main`)**: Windows 11 · Ryzen 5 7500F · 32GB DDR5 · **NVIDIA RTX 5060 Ti 16GB VRAM** (`BAAI/bge-m3` 시맨틱 임베딩, Ollama `qwen2.5:14b`, PyQt6 콕핏, 3-Tier 파일명 시간 우선 인테이크, Closed-Loop 자율 학습).
- **24/7 Server PC (`os-server`)**: **Windows 10 + PowerShell 5.1** · Zero-Qt / Zero-GPU FastAPI + SQLite WAL SSOT · Caddy LAN HTTPS + Cloudflare Tunnel · PWA (`/admin`, `/pickup`) + Android Capacitor 래퍼.
- **동적 멀티스토어 레지스트리 (`/api/v3/control-plane/stores`)**: 기본 2개 스토어(`ninety_nine`, `damine`)를 유지하면서 동적 N개 위탁 센터로 확장 가능.

### 1.2 시스템 설계 5대 절대 원칙
1. **단일 진실 공급원(SSOT)**: `os-server`의 `SQLite (WAL 모드, 마이그레이션 24개)`가 상품·원가·재고·채널 상태의 SSOT이며, `ninety-nine-vintage`(Supabase)와는 HMAC 웹훅/Outbox로 도메인 분리 양방향 연동한다.
2. **로컬 GPU 1차 오프로딩 & 통합 FinOps (`/api/v3/control-plane/finops/budget`)**: 샷 분류·OCR·임베딩·코칭은 RTX 5060 Ti 로컬 우선(0원)으로 처리하고, 클라우드 예산은 통합 주간 원장(80% 로컬 전용 / 100% 무료 모델 폴백)으로 통제한다.
3. **자율 톱니바퀴 엔진 & L1 고속 회전 (`auto_markdown.py`, `up_scheduler.py`)**: 5/10/15/21일 고속 회전, 1kg=5,000원 BEP 하한, 번장 무료 UP 5개 + 유료 UP 잔여량 관리, 3회 연속 실패 킬스위치를 적용한다. **다미네 20:55~22:00 KST 락아웃 및 02:45~03:15 리부트 구간**에는 모든 L1 쓰기를 절대 차단한다.
4. **자사몰 숨쉬기 프로젝트 (`pulse_emitter.py`) & 당일발송 금지 (`nnos_shared.copy_guard`)**: `HubEventBus`의 100% 실제 판매·입고·가격인하 이벤트를 익명화(Zero PII)하여 `ninety-nine-vintage`로 실시간 송출하며, 모든 출고 안내는 `1~3영업일 순차 출고`로 통일한다.
5. **Main–Server 완전 절연 (`main-pc-isolation.md`)**: `os-main`은 `os-server` SQLite DB에 직접 접근하지 않으며, 모든 쓰기와 경영 조회(`/api/v3/executive/*`, `/api/v3/bunjang/up-credits`)는 HTTP REST + SSE + 오프라인 스풀 큐를 경유한다.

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
