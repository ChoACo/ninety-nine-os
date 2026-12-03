# Ninety-Nine OS v2.1 Master Architecture Specification

> **문서 목적 (AI 협업 기준 문서)**:
> 본 문서는 **Ninety-Nine OS v2.1**의 단일 아키텍처 헌법(Constitution)이다.
> `Gemini 4 Carbon`(코어 엔진·동시성·트랜스포트·오케스트레이션 담당)과 `DeepSeek V4 Flash Free`(도메인 이식·파서·리포지토리·UI 위젯·단위 테스트 담당)는 모든 PR 작성 시 본 문서의 **레이어 의존성 규칙, SQLite WAL 트랜잭션 규약, 정수형 금액 단위, 하드웨어 자원 한계**를 엄격히 준수해야 한다.

---

## 1. 실행 하드웨어 환경 및 가동 패턴 전제

### 1.1 타깃 로컬 머신 스펙
- **CPU**: AMD Ryzen 5 7500F (6 Cores / 12 Threads, SVM 가상화 ON)
- **RAM**: 32GB DDR5
- **GPU**: **NVIDIA RTX 5060 Ti 16GB VRAM** (Blackwell 아키텍처 `sm_120` — PyTorch `cu128` 이상 필수)
- **가동 스케줄**: **일일 약 6시간 활성 (`17:00 ~ 23:00 KST`), 그 외 시간(`23:00 ~ 익일 17:00`) Windows 절전 모드**

### 1.2 시스템 설계 4대 절대 원칙
1. **단일 진실 공급원(SSOT)**: 분산 JSON 파일을 일절 사용하지 않는다. 모든 재고·리스팅·회전 상태·작업 큐·예산 기록은 `SQLite (WAL 모드)` 단일 원장과 불변 `sku_events` 테이블에 원자적으로 기록한다.
2. **로컬 GPU 1차 오프로딩 (`$0` API 우선)**: 샷 분류(`SigLIP`), 라벨/케어라벨 `OCR`, 과거 판매 상품 유사 검색(`Visual RAG`), 스튜디오 세그멘테이션(`BiRefNet` + 자연 그림자) 및 선택형 가상 모델 착샷(`CatVTON`)은 로컬 16GB VRAM에서 처리하여 주간 `$10` OpenRouter 예산을 고난도 추론에만 집중한다.
3. **Sleep-Resilient & Catch-Up 스케줄링**: 24시간 상시 실행 `cron`을 가정하지 않는다. 기동 및 절전 복귀 즉시 **`[1. 판매 스캔 & 타 채널 즉시 품절 → 2. 14일 폐기 → 3. 가격 인하 → 4. 익일 10:00 밴드 예약 장전]`** 순서를 강제하는 `WakeCatchUpScheduler`로 동작한다.
4. **Fail-Closed 자동화**: 버튼 클릭만으로 게시/품절 성공을 추론하지 않는다. `PUBLISH`는 마켓 등록 완료와 원격 상품번호를 검증한 경우에만 활성 재고로 전환하고, 실패·중단은 미등록 상태에서 재시도 가능하게 둔다. 판매 후 형제 채널 `DELIST`가 확인되지 않은 경우는 `RECONCILE_REQUIRED`로 격리하여 이중 판매를 방지한다.

---

## 2. 디렉터리 구조 및 레이어 의존성 규칙 (Strict DAG)

### 2.1 디렉터리 레이아웃 (`src/nnos`)
```text
ninety-nine-os/
├── ARCHITECTURE.md                      # 본 아키텍처 기준 문서
├── pyproject.toml
├── assets/                              # 공식 번들 자산 (카테고리 JSON, DOM 기준값 등)
├── src/nnos/
│   ├── config/                          # [Layer 0.5] 경로 정책 및 모델 캐시/아카이브 드라이브 분리
│   │   └── paths.py
│   ├── domain/                          # [Layer 0] 외부 I/O 의존성 0인 순수 도메인 계층
│   │   ├── enums.py
│   │   ├── entities.py
│   │   ├── state_machine.py
│   │   ├── uid.py                       # (PR-1.2) 사진 바이트 순서 무관 SHA-256 UID
│   │   ├── normalization.py             # (PR-1.2) 브랜드·성별/키즈 가드레일·사이즈 정규화
│   │   ├── categories.py                # (PR-1.2) 번개장터 카테고리 규칙
│   │   └── pricing.py                   # 채널별 가격/감가 규칙
│   ├── ledger/                          # [Layer 1] SQLite WAL SSOT 원장 & Outbox 트랜잭션
│   │   ├── connection.py
│   │   ├── migrations/001_initial_ssot.sql
│   │   ├── unit_of_work.py
│   │   ├── sku_repo.py                  # (PR-1.3)
│   │   ├── listing_repo.py              # (PR-1.3)
│   │   ├── band_rotation_repo.py        # (PR-1.3)
│   │   ├── outbox_repo.py               # (PR-1.3)
│   │   └── checkpoint_repo.py           # (PR-1.3)
│   ├── budget/                          # [Layer 1] 주간 $10 ($5 intake / $5 ops) 예산 통제기
│   │   └── governor.py                  # (PR-1.4)
│   ├── gpu/                             # [Layer 1.5] RTX 5060 Ti 16GB 로컬 GPU 오프로딩 워커
│   │   ├── vram_orchestrator.py         # (PR-2.1) Tier A/B/C 배타적 VRAM 로드·유휴 자동 언로드
│   │   ├── worker.py                    # (PR-2.1)
│   │   ├── shot_and_rag.py              # (PR-2.2) SigLIP 샷 분류 + Visual RAG 임베딩
│   │   ├── label_ocr.py                 # (PR-2.2) 로컬 라벨 OCR
│   │   └── studio/                      # (PR-2.3 ~ 2.4) BiRefNet 그림자 합성 & 선택형 CatVTON
│   ├── intelligence/                    # [Layer 2] 3단 폭포수(Local GPU -> Local Cache -> OpenRouter)
│   ├── lifecycle/                       # [Layer 2] 판매/폐기 30일 경과 이미지 콜드 아카이빙
│   ├── transports/                      # [Layer 2] WebCDP (Sleep-Heal) & MobileADB 확장 슬롯
│   ├── channels/                        # [Layer 3] Bunjang / Fruits / Band (BandBidParser) / Mobile Slots
│   ├── orchestrator/                    # [Layer 4] WakeCatchUpScheduler & CrossChannelLock
│   └── hud/                             # [Layer 5] 예외 중심(Exception-First) PyQt6 관제탑 UI
└── tests/
    ├── unit/
    ├── integration/
    └── contract/
```

### 2.2 레이어 참조 금지 규칙 (필수 준수)
- `domain` 계층은 표준 라이브러리 외 어떤 외부 패키지나 `sqlite3`, `playwright`, `PyQt6`, 네트워크 모듈도 import 할 수 없다.
- `channels/*` 어댑터끼리는 서로 절대 import 하지 않는다 (`BandAdapter`는 `BunjangAdapter`를 알지 못하며, 크로스-채널 동기화는 오직 `ledger.unit_of_work` + `orchestrator`가 수행한다).
- 모든 OpenRouter HTTP 호출은 반드시 `BudgetGovernor.ExecutionLease`를 획득한 상태에서만 실행되어야 한다.
- 모든 AI 모델 가중치(`HF_HOME`, `TORCH_HOME`, `PADDLE_HOME`, `U2NET_HOME`)는 `config.paths.apply_model_cache_environment()`가 지정한 분리 경로에만 저장되어야 한다.

---

## 3. 데이터 및 상태머신 불변 규약

### 3.1 SKU 생명주기 상태머신 (`SkuState`)
`SOURCED → PHOTOGRAPHED → ANALYZED → LISTED → ROTATING → SOLD | LIQUIDATED`

- **종단 상태 불변성**: 일단 `SOLD` 또는 `LIQUIDATED`에 도달한 SKU는 어떠한 경우에도 다른 상태로 되돌아갈 수 없다 (`TERMINAL_SKU_STATES`).
- **판매 확정(`SOLD`) 필수 조건**: `final_sold_price >= 0` (원화 정수) 및 `sold_channel` 비어 있지 않음.
- **크로스-채널 재고 잠금 원자성**: 한 채널에서 `SOLD` 감지 시 **단일 `BEGIN IMMEDIATE` 트랜잭션** 안에서:
  1. `skus.state = 'SOLD'` 및 `lock_version = lock_version + 1` 갱신 (이미 `SOLD`/`LIQUIDATED`이면 `InventoryAlreadyLockedError` 발생)
  2. 판매 발생 리스팅을 `SOLD_HERE`로 전환
  3. 동일 `sku_id`의 타 채널(및 타 밴드 계정) `RESERVED`/`ACTIVE` 리스팅 전부를 `DELIST_QUEUED`로 전환
  4. `outbox_jobs`에 최우선 순위(`priority = 10`) `DELIST` 작업을 멱등키(`delist:{sku_id}:{listing_id}`)로 적재
  5. `sku_events`에 동일 `correlation_id`로 불변 감사 이벤트를 추가한다.

### 3.2 금액 및 비용 정수화 규약
- **상품 원가·노출가·낙찰가(`final_sold_price`)**: 부동소수점 없이 대한민국 원화 `INTEGER` (`KRW`)로만 기록한다.
- **OpenRouter API 예산 및 정산 비용**: `$1.00 = 1,000,000 micro_usd` (`INTEGER`)로만 기록한다.
  - `intake` 버킷 주간 한도: `5_000_000 micro_usd` ($5.00)
  - `ops` 버킷 주간 한도: `5_000_000 micro_usd` ($5.00)
  - `80%` (`4_000_000 micro_usd`) 도달 시 `DEGRADED_80` 자동 전환, `100%` 도달 시 `BLOCKED_100` 차단.

### 3.3 SQLite WAL 트랜잭션 작성 수칙 (`DeepSeek V4 Flash Free` 필독)
1. `sqlite3.connect()`를 직접 호출하지 말고 반드시 `nnos.ledger.connection.LedgerDatabase`를 사용한다.
2. 쓰기 트랜잭션(`LedgerUnitOfWork`) 내부에서 네트워크 요청, Playwright 브라우저 조작, GPU 추론, `time.sleep()` 등 블로킹 I/O를 절대 수행하지 마라. 쓰기 트랜잭션은 순수 메모리/SQL 연산만 수행하고 수 밀리초 내에 `COMMIT` 되어야 한다.
3. `sku_events` 테이블에는 `INSERT`만 허용되며 `UPDATE`/`DELETE` 시도 시 DB 트리거가 즉시 트랜잭션을 `ABORT` 시킨다.

### 3.4 PR-4.6a 확정 운영 규칙
- **판매 완료 후 크로스-채널 정리**: BAND에서 판매된 SKU는 거래 기록 보존을 위해 BAND 게시글을 삭제하지 않으며 번개장터·후루츠 리스팅만 `DELIST` 큐에 넣는다. 번개장터/후루츠 판매 시 반대 마켓 리스팅은 삭제한다. BAND 게시글은 `/my/post`에서 댓글 수를 확인하여 댓글 0개(또는 `reserved://` 예약글)는 삭제하고, 댓글이 있으면 게시글은 보존한 채 `"판매완료"` 댓글을 1회만 작성한다.
- **번개장터·후루츠 가격 인하**: 최초 등록가를 기준으로 D+3에 2,000원, D+6에 누적 5,000원을 인하한다. 판매가 하한은 기본 10,000원이며 설정 가능하고, 원가 하한이 더 높으면 원가를 우선한다.
- **BAND 자동 이관 보호**: `attributes_json.band_protected = true` 및 40,000원 초과 명품 브랜드는 자동 이관하지 않는다. 40,000원 이하 상품과 비시즌/장기 체화 상품은 이관 가능하다. 고가 상품은 현재/다음 계절 시즌 의류(겨울+봄, 봄+여름, 여름+가을, 가을+겨울)를 보존한다. 시즌 판정과 금액 기준은 순수 `domain.band_eligibility` 함수가 담당한다.

---

## 4. 기존 `../ninety-nine-shell` 검증 자산 참조 가이드
- **순수 도메인 이식 원본**: `../ninety-nine-shell/core/catalog_normalization.py`, `catalog_categories.py`, `band_inventory.py`(`compute_item_uid`, `select_rotation_batch`), `secure_store.py`
- **채널 매퍼/엑셀 원본**: `../ninety-nine-shell/core/exporter.py` (번개장터 35열 공식 양식), `fruits_mapper.py`, `fruits_dynamic_dom.json`, `bunjang_categories.json`
- **DOM 셀렉터 기준 스냅샷**: `../ninety-nine-shell/band_my_posts_dom.html`, `bunjang_bulk_dom.html`, `fruits_upload_dom.html`
  - 특히 네이버밴드 `/my/post` 스캔 시 반드시 `[data-viewname="DMyWritingView"]` 경계를 검증하고, `comment_count > 0` 포스트는 `_commentToggleBtn`을 펼쳐 `BandBidParser`로 최고가 입찰 댓글을 `final_sold_price`로 기록한다.

---

## 5. 단계별 PR 로드맵 요약
- **Phase 1 (SSOT & Budget)**: `PR-1.1` (완료 기준: WAL 원장·상태머신·경로 격리) → `PR-1.2` (도메인 정규화/UID 이식) → `PR-1.3` (Ledger Repositories) → `PR-1.4` (`BudgetGovernor` & AI 라우터)
- **Phase 2 (Local GPU 16GB)**: `PR-2.1` (`VRAMOrchestrator` & `LocalGPUWorker`) → `PR-2.2` (`SigLIP` Visual RAG + 로컬 OCR) → `PR-2.3` (`BiRefNet` + 자연 그림자) → `PR-2.4` (`CatVTON` 착샷 플러그인)
- **Phase 3 (Channels & Sleep-Heal)**: `PR-3.1` (`WebCDPTransport` Sleep-Heal & `SleepGuard`) → `PR-3.2` (`BandBidParser` & 로테이션 플래너) → `PR-3.3` (`BandAdapter`) → `PR-3.4` (`BunjangAdapter`, `FruitsAdapter`, `MobileADB` 슬롯)
- **Phase 4 (Catch-Up & HUD)**: `PR-4.1` (`WakeCatchUpScheduler` 17:00~23:00 런북) → `PR-4.2` (30일 미디어 콜드 아카이버 & 사입 파이프라인) → `PR-4.3` (예외 중심 PyQt6 HUD) → `PR-4.4` (v1 마이그레이션 & 번인 검증)
