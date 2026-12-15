# Ninety-Nine OS 마스터 목표 기준서 (Target Specification & Audit Baseline)

- **최종 갱신일:** 2026-12-15
- **기준 저장소:** `ChoACo/ninety-nine-os` (라이브 허브 배포 커밋: `0d23904`, PR-130 패치 대기: `cb58ceb`)
- **운영 스토어 (2개 고정):**
  - **나인티나인**: 메인 PC `D:\OS\data` / 서버 허브 `C:\OS\data`
  - **다미네옷가게**: 메인 PC `D:\OS\data_damine` / 서버 허브 `C:\OS\data_damine`
- **프로덕션 허브:** LG 15U56 24/7 경량 허브 (`0.0.0.0:8799`, Cloudflare Tunnel `https://os.ninety-nine-vintage.store`, Google Drive 백업 미러 `G:\내 드라이브\NinetyNineOS_Backups`)

---

## 1. 최종 목표 (North Star)

1회 상품화(촬영·누끼·AI 분석)로 주요 판매 채널(번개장터 · 네이버밴드 · 추후 자사몰/후르츠)에 유통하고, 단일 원장(SQLite WAL SSOT)을 기준으로 재고·가격·로테이션·판매·픽업·정산을 무결하게 동기화하는 **실무 운영 완성형 멀티채널 중고 의류 커머스 OS** 구축.

- **운영 모델:** 24/7 상시 경량 허브(서버 PC)가 단일 원장(Single Writer)·웹앱·Chrome CDP·자율 스케줄을 전담하고, 메인 PC(RTX 5060 Ti, PyQt6 HUD)는 촬영·그룹핑·누끼·GPU AI 분석 및 양방향 동기화 관제 워크스테이션으로 동작한다.
- **스코프 경계:** 실무 운영 완성(촬영→발행→로테이션→판매확정→교차정리→픽업→백업)에 집중. 매입 원가 분석·경영 BI 및 N개 스토어 일반화 오버엔지니어링은 제외.

---

## 2. 절대 불변 규칙 (Hard Invariants)

감사 시 아래 항목 위반 여부는 최우선(P0)으로 점검한다.

1. **HUD 계층 DB 격리:** `src/nnos/hud/` 내부에서 `sqlite3` 또는 raw SQL 직접 실행 금지 (반드시 Service/Repository 경유).
2. **Hub 경량 격리:** `src/nnos/hub/` 및 `requirements-hub.txt`에서 `PyQt6`, `nnos.hud`, `torch` 의존성 완전 금지.
3. **번개장터 원격 삭제 금지 (단, 7일 유예 예외 허용):**
   - 교차 채널 즉시 판매 정리 시 번개장터 원격 삭제 절대 금지 — 반드시 숨김(`hidden=True`)만 수행.
   - **승인된 예외:** 네이버밴드에서 판매 확정 후 **7일 유예 기간이 경과한 상품**에 한해 `cleanup_band_sold_bunjang_after_grace` 경로로 번개장터 원격 자동 삭제 허용.
4. **다미네옷가게 브랜드·권한 격리:**
   - `plain_description=True` (나인티나인 헤더·공지 제외), `force_disable_watermark=True` (99 워터마크 영구 비활성) 강제.
   - 다미네 밴드 **계정 2(`slot2`)**는 로테이션 발행·스캔에 사용 가능하나, **21:00 댓글 마감 / 21:30 댓글 열기 락아웃 및 낙찰자 멘션 자동화(`assert_damine_leader_scope`)는 계정 1(`default` 리더 계정) 전용**으로 엄격 격리.
5. **레거시·확장 모듈 호환성 유지:** `fruits`, `storefront`, 레거시 허브 `src/nnos/hub/web/index.html` 호환성 깨뜨리지 않음.
6. **외부 원본 보호:** 사용자 원본 사진 폴더 및 NTFS 정션(`AppData\Local\NinetyNineOS` → `D:\OS\data`) 절대 수정·삭제 금지.
7. **검증 게이트:** 매 PR마다 `ruff check src tests` 0 errors, 관련 `pytest` 통과, 웹앱 JS 문법 검증 통과 필수.

---

## 3. 현재까지 완료된 주요 마일스톤 (PR-1 ~ PR-130)

- **v2.0 ~ v2.2 (PR-30 ~ PR-71):** 4축 상태 분리, 3-계층 독립 IA(아코디언 네비게이션 + 채널별 작업실), 번장 7일 판매완료 동기화, 엄격 브랜드·사이즈 교차 매칭, 노쇼·반품 원장 복구, 다미네 21:00 정각 마감 자동화, 자율 톱니바퀴 오케스트레이터(Clockwork Engine).
- **v2.5 24/7 허브 및 프로덕션 하드닝 (PR-88 ~ PR-108):** Zero-Qt 24/7 허브 데몬, 메인 PC 양방향 동기화(`WorkstationSyncCoordinator`), Single-CDP 원격 위임(`RemoteCdpCommandDelegate`), 일일 SQLite WAL 온라인 백업 + Google Drive 미러링, 요청 상한/IP Rate Limit/보안 헤더/SSE 제한, 자가 업데이트 실패 시 자동 `git reset --hard` 롤백, 회전 로그(`logs/hub.log`).
- **코드 부채 해소 & GPU 긴급 안정화 (PR-114 ~ PR-118b):** 대형 모놀리스 분리(`bunjang_market_pricing`, `openrouter_client`, `proshop_edit`, `cashflow_liquidation_view`), 무음 예외 로깅 전환, `PROCESS_GPU_LOCK` + AI→누끼 직렬화로 크래시 차단, 밴드 사진 SHA-256 `media_vault` 영구 캐싱.
- **웹앱 v3/v4 네이티브 개편 (PR-122 ~ PR-130):**
  - RBAC 다중 토큰(`/admin` 마스터 vs `/pickup` 직원 전용).
  - Phase A (PR-127): 네이티브 앱 셸(`sheet.js`, `gestures.js`, `backnav.js`, SW 업데이트 배너).
  - Phase B ~ B.4 (PR-128 ~ PR-129.2, 운영 배포 완료): `/pickup` 3-슬롯 무한 루프 터치 캐러셀, 라이트박스 드래그 스와이프, 무의존성 네이티브 RFC 8291/8292 Web Push(`web_push.py`) + 404/410 자동 정리, 밴드 픽업 `updated_at` 필터 수정, 밴드 개요 정확 `COUNT(*)`, 다미네 `slot2` 해금, `/admin` HUD 스캔 진행률 수정.
  - Phase C (PR-130, 패치 완료): `/admin` 모바일 커맨드 센터(실시간 SSE 진행률, 다미네 21시 마감 상태 카드, 밴드 검색·상세 시트, 로테이션 가격대 필터·전체선택·시작가 커스텀·타임라인 미리보기).

---

## 4. 3대 영역별 현행 목표 및 감사 중점 항목

### 영역 A — 메인 PC 데스크톱 OS (`src/nnos/hud/`, `orchestrator/`, `services/`, `gpu/`, `channels/`, `ledger/`)
- **목표:**
  - 체감 지연·프리징·불안정성 0 (메인 스레드 블로킹, 과도한 주기 타이머, 무거운 동기 프리워밍, 메모리/스레드/시그널 누수 제거).
  - 스토어 전환(나인티나인 ↔ 다미네) 시 잔여 타이머·위젯·백그라운드 워커 완전 정리.
  - RTX 5060 Ti GPU 작업(그룹핑·누끼·AI 분석) OOM·교착·크래시 0.
  - 허브 양방향 동기화 및 원격 CDP 위임 시 충돌·중복 실행·데이터 불일치 0.
  - 대형 파일(`hud/app.py`, `analysis_service.py` 등) 구조 정리 및 잔여 무음 예외(`except: pass`) 제거.

### 영역 B — 서버 PC 24/7 경량 허브 (`src/nnos/hub/`, `orchestrator/`, `channels/`, `ledger/`)
- **목표:**
  - 무인 24/7 장기 연속 가동 시 메모리 누수·좀비 Chrome 프로세스·SQLite lock 경합 0.
  - 다미네 21:00/21:30 마감 락아웃 및 자동 멘션 100% 정시 성공.
  - 번장·밴드 Chrome CDP 세션 만료 조기 감지, 명확한 알림, 원클릭/자동 복구.
  - 일일 SQLite WAL 백업 + Google Drive 미러링 무결성 및 실제 복원 가능성 보장.
  - 보안(토큰 인증, CORS/헤더, Rate Limit, 경로 탐색 방지, SSE 연결 누수 방지) 및 자가 업데이트 무결성.

### 영역 C — 모바일·어머니 PC 웹앱 (`src/nnos/hub/web/`, `sw.js`, `web_push.py`)
- **목표:**
  - `/pickup` 및 `/admin`의 네이티브 앱급 터치 반응성·스크롤·뒤로가기·이미지 로딩 속도.
  - 서비스워커(`sw.js`) 캐시 무효화 및 업데이트 시 구버전 고착/하얀 화면 0.
  - Web Push(Android/iOS/Desktop) 발송 안정성, 만료 구독 정리, 알림 클릭 딥링크 정확성.
  - **Phase D 예정 범위:** 앱 내 알림 히스토리 센터(놓친 판매·오류 타임라인), 허브 헬스 대시보드(DB/백업/크롬 세션/원클릭 복구), 기기별 푸시 구독 관리.

### 향후 확장 백로그 (v2.0.5 ~ v3.0)
- **v2.0.5:** 자사몰(`https://www.ninety-nine-vintage.store`) 표준 REST 어댑터 직결 (Tier 0 채널).
- **v2.1:** 후르츠패밀리(웹) 독립 형제 모듈 편입.
- **보류:** 나인티나인 ↔ 다미네 1클릭 재고 이관, Tier 2 모바일 채널(당근마켓 등).

---

## 5. 감사 시 추가 평가 요구사항 (목표 자체에 대한 비판적 리뷰)

단순 코드 버그 검출을 넘어 아래 4가지를 반드시 함께 보고한다:
1. **목표 대비 미달/누락 항목:** 위 1~4장의 목표 중 현재 코드에서 미구현·부분 구현·회귀(regression)된 기능.
2. **목표 문서 자체의 허술한 점·모순:** 현재 목표 기준서에서 빠진 리스크(예: 장애 복구 절차, 데이터 정합성 검증, 모니터링, 테스트 사각지대, 보안 홀)나 서로 충돌하는 규칙.
3. **기능 개선·개편·추가·제거 제안:** 실무 효율과 안정성을 크게 높일 수 있는 구체적 제안(우선순위·예상 난이도·영향 범위 포함).
4. **즉시 착수할 다음 스프린트 로드맵 초안:** P0 안정화 → P1 기능 완성(Phase D 포함) → P2 구조 개편 순서로 실행 가능한 PR 단위 제안.
