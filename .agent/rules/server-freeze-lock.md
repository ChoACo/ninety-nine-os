# Ninety-Nine OS Server (`os-server`) — FROZEN GUARDRAILS

이 저장소(`D:\OS\os-server`)는 24시간 운영 중인 **Ninety-Nine OS v3 서버**의 완성본이며, **동결(FROZEN)** 상태입니다.

## 절대 규칙
1. **무단 리팩토링·경량화·간결화·삭제 금지:**
   - `PROTECTED_SERVER_MANIFEST.json`에 등록된 핵심 파일(21:00 마감, 21:05 멘션, 단일 두뇌 EventBus/캐시, 보안/RBAC, Admin/Pickup 웹)은 사용자의 명시적 지시 없이 절대 수정·축소·통합·간결화하지 마세요.
2. **메인 PC 앱 개발은 반드시 별도 폴더(`D:\OS\os-main`)에서 진행:**
   - 카메라 촬영, 스튜디오 편집, AI 등록, 로컬 UI 등 메인 PC 기능은 `D:\OS\os-main`에서만 작성하며, `os-server`의 코드나 로컬 SQLite를 직접 수정/접근하지 않습니다.
   - `os-main`은 오직 공식 HTTP REST + SSE API(`/api/v3/ingest/sku`, `/api/stores/*`, `/api/v3/events`)로만 서버와 통신합니다.
3. **의도적 서버 수정 시 필수 절차:**
   - 사용자 승인 후 `NNOS_UNLOCK_SERVER=1`로 커밋 잠금을 해제하고, 수정 후 반드시 `ruff check` 및 `pytest -o addopts="" tests/v3_server` 전체 통과를 확인한 뒤 커밋·푸시하세요.
   - 사고 시 황금 기준선 태그 `v3.0-golden-lock`으로 복원할 수 있습니다.
