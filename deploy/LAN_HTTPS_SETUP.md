# LAN HTTPS 단일 Origin + 분할 DNS 구축 가이드

## 목표 구조

```
[홈 Wi‑Fi 클라이언트]
  └─ DNS 질의(os.ninety-nine-vintage.store) → 서버 PC 192.168.219.105:53 (분할 DNS)
       ├─ 대상 도메인 A  → 192.168.219.105  (AAAA/HTTPS/SVCB 등은 NODATA)
       └─ 그 외 도메인    → 1.1.1.1 / 8.8.8.8 로 포워딩
  └─ https://os.ninety-nine-vintage.store:443 → Caddy(서버 PC, LAN 전용)
       └─ reverse_proxy → 127.0.0.1:8799 (uvicorn)
          · CF-Connecting-IP 제거
          · X-Forwarded-For / X-Real-IP 를 실제 LAN 클라이언트 IP로 덮어쓰기
          · Let's Encrypt 인증서를 Cloudflare DNS-01 로 자동 발급/갱신

[외부/모바일 데이터]
  → https://os.ninety-nine-vintage.store → Cloudflare Tunnel(Cloudflared 서비스)
     → 127.0.0.1:8799 (기존 경로 그대로 유지)

[메인 PC ↔ 서버 PC 직접 통신]
  → http://192.168.219.105:8799 (기존 LAN API 경로 유지)
```

- 모든 UI/APK/브라우저는 canonical origin `https://os.ninety-nine-vintage.store` 하나만 사용합니다.
- 홈 Wi‑Fi에서만 로컬 DNS가 해당 도메인 A 레코드를 서버 PC LAN IP로 응답하므로 Cloudflare 트래픽을 우회합니다.
- 같은 origin(HTTPS)을 쓰기 때문에 LAN/외부 접속이 같은 기기·세션(localStorage, Service Worker, 푸시 구독)으로 인식됩니다.
- 레거시 `http://192.168.219.105:8799/admin|pickup` HTML 진입은 저장된 토큰을 `#nnos_handoff=` 프래그먼트로 넘겨 canonical HTTPS로 자동 이동합니다. (`/` 루트는 기존 404 유지)
- 브라우저 Web Push는 알림 전용 Service Worker(`/sw.js`, fetch 캐시 없음)를 사용하고, 네이티브 APK는 기존 FCM 경로를 유지합니다.

## 사전 준비

1. 서버 PC(`192.168.219.105`, Windows 10 / PowerShell 5.1) 관리자 권한
2. 서버 PC 저장소 `C:\OS\ninety-nine-os-v3` 가 최신 `v3` 커밋으로 업데이트되어 있을 것 (GitHub Actions self-update)
3. `.venv-hub` Python 환경 (install 스크립트가 `dnslib` 자동 설치)
4. **Cloudflare API 토큰** — zone `ninety-nine-vintage.store` 범위의 `Zone:Read` + `DNS:Edit` 권한
   - Cloudflare 대시보드 → My Profile → API Tokens → Create Token
   - 템플릿 `Edit zone DNS` 사용 시 Zone:Read/DNS:Edit 포함. 토큰 값은 절대 채팅·로그·명령줄 인자에 남기지 말고 서버 PC의 보호된 파일에만 저장합니다.
   - DNS-01 챌린지가 이 토큰으로 `_acme-challenge.os.ninety-nine-vintage.store` TXT 레코드를 생성/삭제합니다.

## 1) 서버 PC: 분할 DNS 설치 (토큰 불필요)

서버 PC의 관리자 PowerShell에서:

```powershell
cd C:\OS\ninety-nine-os-v3
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\install_lan_dns.ps1
```

수행 내용:
- `.venv-hub` 에 `dnslib>=0.9.25,<1` 설치(없을 때만)
- Windows 방화벽 인바운드 UDP/TCP 53을 `192.168.219.0/24` 에서만 허용
- 예약 작업 `NinetyNineOS_LAN_DNS` 등록(AtStartup + AtLogOn, supervisor 재시작)
- `127.0.0.1:53` 실제 UDP 질의로 A 응답 / AAAA·HTTPS NODATA 검증

수동 확인:

```powershell
Resolve-DnsName -Server 192.168.219.105 -Name os.ninety-nine-vintage.store -Type A
Resolve-DnsName -Server 192.168.219.105 -Name os.ninety-nine-vintage.store -Type AAAA
Resolve-DnsName -Server 192.168.219.105 -Name example.com -Type A
```

- A 질의 → `192.168.219.105`
- AAAA/HTTPS/SVCB 질의 → 레코드 없음(NOERROR/NODATA) → 브라우저가 공인 IPv6/HTTPS 레코드로 우회하지 않음
- 그 외 도메인 → 업스트림(1.1.1.1, 8.8.8.8) 응답

## 2) 서버 PC: Cloudflare 토큰 저장 및 Caddy HTTPS 설치

토큰은 파라미터(`-CloudflareToken`)로 넘기지 말고, 서버 PC에서 ACL이 제한된 토큰 파일에 먼저 저장한 뒤 install 스크립트를 실행하는 방식을 권장합니다.

```powershell
# 예: C:\ProgramData\NNOS\caddy\cloudflare.token 파일에 토큰 한 줄 저장 (값은 출력하지 않음)
$dir = 'C:\ProgramData\NNOS\caddy'
New-Item -ItemType Directory -Path $dir -Force | Out-Null
$tok = Read-Host 'Cloudflare API token (Zone:Read + DNS:Edit)' -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($tok)
try {
    $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    [IO.File]::WriteAllText((Join-Path $dir 'cloudflare.token'), $plain.Trim(), (New-Object System.Text.UTF8Encoding($false)))
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
}
$acl = Get-Acl (Join-Path $dir 'cloudflare.token')
$acl.SetAccessRuleProtection($true, $false)
foreach ($r in @($acl.Access)) { [void]$acl.RemoveAccessRule($r) }
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User
$allow = [Security.AccessControl.AccessControlType]::Allow
$full = [Security.AccessControl.FileSystemRights]::FullControl
foreach ($sid in @($me, (New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')), (New-Object Security.Principal.SecurityIdentifier('S-1-5-18')))) {
    $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid, $full, $allow)))
}
Set-Acl (Join-Path $dir 'cloudflare.token') $acl

cd C:\OS\ninety-nine-os-v3
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\install_lan_https.ps1
```

(대안: 서버 PC 프로세스 환경변수 `CF_DNS_API_TOKEN` 에만 토큰을 설정한 뒤 실행. 스크립트는 인자 → 환경변수 → 기존 토큰파일 → `.env.prod` 키 순으로 탐색합니다. 토큰이 없으면 즉시 중단합니다.)

수행 내용:
- `C:\ProgramData\NNOS\caddy` 디렉터리/토큰 파일 ACL 제한 (현재 사용자·Administrators·SYSTEM만 FullControl)
- `https://caddyserver.com/api/download?os=windows&arch=amd64&p=github.com/caddy-dns/cloudflare` 에서 Cloudflare DNS 플러그인 포함 Caddy 다운로드 및 `dns.providers.cloudflare` 모듈 검증
- `deploy/Caddyfile.lan` 렌더링 → `caddy validate` 통과 확인 (오류 출력 시 토큰값은 `[REDACTED]` 처리)
- 방화벽 인바운드 TCP 443을 `192.168.219.0/24` 에서만 허용 (공유기 포트포워딩 금지)
- 예약 작업 `NinetyNineOS_LAN_Caddy` 등록(AtStartup + AtLogOn, supervisor 재시작)
- Caddy 시작 후 `https://os.ninety-nine-vintage.store/api/client/access-check` 를 `--resolve ...:443:127.0.0.1` 로 호출해 신뢰된 인증서 + HTTP 200 이 될 때까지 최대 120초 대기

로그:
- `C:\ProgramData\NNOS\caddy\logs\caddy.log`
- `C:\ProgramData\NNOS\caddy\logs\caddy_stdout.log`
- `C:\ProgramData\NNOS\caddy\logs\caddy_stderr.log`

토큰 교체/재실행 시에는 토큰 파일 내용을 갱신하고 `install_lan_https.ps1` 을 다시 실행합니다(또는 작업 재시작).

## 3) 사용자/공유기 작업: 홈 Wi‑Fi 기기들이 서버 DNS를 쓰도록 설정

둘 중 하나를 선택합니다(공유기 설정은 사용자만 가능).

- **방법 A (권장): 공유기 LAN DHCP DNS 서버를 `192.168.219.105` 로 설정**
  - 공유기 관리자 페이지 → LAN/DHCP 설정 → DNS 서버(배포/DNS) = `192.168.219.105`
  - Wi‑Fi 기기 재연결 또는 DHCP 갱신
  - 공유기 WAN DNS는 기존 값 유지
- **방법 B: 기기별 Wi‑Fi 고정 DNS 설정**
  - 메인 PC/폰의 해당 Wi‑Fi 설정을 고정 IP로 바꾸거나 고정 DNS에 `192.168.219.105` 입력(게이트웨이/기존 IP와 충돌 주의)
  - 예: Windows 어댑터 DNS를 `192.168.219.105` 로 설정

주의:
- 서버 PC 자신의 DNS는 `192.168.219.105` 로 바꿀 필요가 없습니다(바꿔도 외부 질의는 업스트림으로 포워딩되지만 불필요).
- Android Private DNS / Chrome Secure DNS / iOS iCloud Private Relay가 켜져 있으면 DNS가 Cloudflare 등으로 우회되어 LAN 직통 대신 외부 터널 경로를 탑니다. 동작 자체는 정상이지만 LAN 우회를 원하면 해당 기능을 끄거나 자동(DHCP DNS 사용)으로 설정하세요.
- APK는 `server.url` 이 이미 canonical HTTPS이므로 DNS 분기만 적용되면 재빌드 없이 동작합니다.

## 4) 최종 검증 (메인 PC)

```powershell
# 1. 분할 DNS 직접 검증
Resolve-DnsName -Server 192.168.219.105 os.ninety-nine-vintage.store -Type A
Resolve-DnsName -Server 192.168.219.105 os.ninety-nine-vintage.store -Type AAAA
Resolve-DnsName -Server 192.168.219.105 os.ninety-nine-vintage.store -Type HTTPS
Resolve-DnsName -Server 192.168.219.105 www.cloudflare.com -Type A

# 2. LAN Caddy TLS/리버스프록시 검증 (DNS 변경 전에도 --resolve 로 테스트 가능)
curl.exe -sS --resolve os.ninety-nine-vintage.store:443:192.168.219.105 -o NUL -w "%{http_code}\n" https://os.ninety-nine-vintage.store/api/client/access-check
curl.exe -sS --resolve os.ninety-nine-vintage.store:443:192.168.219.105 https://os.ninety-nine-vintage.store/api/client/access-check

# 3. TLS 인증서/헤더 확인: 발급자 Let's Encrypt, SAN에 os.ninety-nine-vintage.store 포함, 응답 헤더에 Cloudflare(server: cloudflare / cf-ray) 없음
curl.exe -sSI --resolve os.ninety-nine-vintage.store:443:192.168.219.105 https://os.ninety-nine-vintage.store/admin
```

DNS 변경 후 브라우저에서 `https://os.ninety-nine-vintage.store/admin` 접속:
- 주소창 자물쇠 정상, 인증서 발급자 Let's Encrypt
- 알림 설정 모달에서 `미지원 브라우저` 문구 없음
- `이 기기 활성` 표시, `/sw.js` Service Worker active, 구독 생성 시 `/api/push/subscribe` 200
- 레거시 `http://192.168.219.105:8799/admin` 입력 시 canonical HTTPS로 토큰 핸드오프되어 자동 로그인
- 외부(모바일 데이터) 접속도 동일 origin/동일 세션으로 동작

## 5) 보안 요약

- 인바운드 443/53 방화벽은 `192.168.219.0/24` 한정, 공유기 포트포워딩 없음
- Caddy admin API는 `127.0.0.1:2019` 바인딩
- Caddy는 업스트림으로 전달하기 전에 `CF-Connecting-IP` / 기존 `X-Forwarded-For` / `X-Real-IP` 를 삭제하고 실제 연결 IP(`{remote_host}`)로 덮어씀 → LAN 클라이언트가 `CF-Connecting-IP` 를 위조해 허용 IP로 통과하는 문제 방지
- Caddy가 `127.0.0.1` 에서 uvicorn으로 연결하므로 uvicorn의 proxy header 신뢰가 `X-Forwarded-For`(Caddy가 설정한 실제 LAN IP)를 올바르게 반영
- Cloudflare 토큰은 ACL 제한 파일에만 저장, 스크립트/로그에 출력하지 않음
- 외부 경로(Cloudflared → 127.0.0.1:8799)는 기존 그대로 동작
