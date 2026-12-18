<#
.SYNOPSIS
    로컬 v3 검증(ruff/pytest) → origin/v3 푸시 → 서버 PC 원격 자가업데이트(/api/hub/self-update) 및 헬스체크 대기 스크립트
.EXAMPLE
    $env:NNOS_ADMIN_TOKEN = "<관리자토큰>"
    pwsh -ExecutionPolicy Bypass -File .\deploy\remote_update_v3.ps1
.EXAMPLE
    pwsh -ExecutionPolicy Bypass -File .\deploy\remote_update_v3.ps1 -AdminToken "<관리자토큰>" -ForceRestart
#>
[CmdletBinding()]
param(
    [string]$RepoRoot = "",
    [string]$ServerUrl = "auto",
    [string]$LanServerUrl = "http://192.168.219.105:8799",
    [string]$CloudServerUrl = "https://os.ninety-nine-vintage.store",
    [string]$Branch = "v3",
    [string]$AdminToken = $env:NNOS_ADMIN_TOKEN,
    [string]$CommitMessage = "",
    [switch]$SkipVerify,
    [switch]$SkipPush,
    [switch]$ForceRestart,
    [int]$WaitHealthSec = 45
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
if ([string]::IsNullOrWhiteSpace($RepoRoot)) {
    $scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
    $RepoRoot = Split-Path -Parent $scriptDir
}

function Resolve-AdminToken([string]$Root, [string]$TokenArg) {
    if ($TokenArg -and $TokenArg.Trim()) { return $TokenArg.Trim() }
    foreach ($name in @(".env.client", ".env.prod", ".env.staging")) {
        $p = Join-Path $Root $name
        if (Test-Path $p) {
            foreach ($line in Get-Content $p -Encoding UTF8) {
                if ($line -match '^\s*NNOS_ADMIN_TOKEN\s*=\s*(.+)$') {
                    $val = $Matches[1].Trim().Trim('"').Trim("'")
                    if ($val -and $val -ne "CHANGE_ME_TO_STRONG_TOKEN") { return $val }
                }
            }
        }
    }
    throw "관리자 토큰이 필요합니다. -AdminToken 인자 또는 NNOS_ADMIN_TOKEN 환경변수를 설정하세요."
}

Set-Location $RepoRoot
$PyExe = Join-Path $RepoRoot ".venv-hub\Scripts\python.exe"
$BaseUrl = $ServerUrl.TrimEnd("/")
if ([string]::IsNullOrWhiteSpace($BaseUrl) -or $BaseUrl -eq "auto") {
    $lanCandidate = $LanServerUrl.TrimEnd("/")
    $cloudCandidate = $CloudServerUrl.TrimEnd("/")
    $lanOk = $false
    try {
        $lanHealth = Invoke-RestMethod -Method Get -Uri "$lanCandidate/api/v3/health" -TimeoutSec 2 -ErrorAction Stop
        if ($lanHealth -and $lanHealth.ok) { $lanOk = $true }
    } catch {
        $lanOk = $false
    }
    if ($lanOk) {
        $BaseUrl = $lanCandidate
        Write-Host "[LAN] 내부 직통 서버 연결 사용: $BaseUrl" -ForegroundColor Green
    } else {
        $BaseUrl = $cloudCandidate
        Write-Host "[CLOUD] 외부 터널 서버 연결 사용: $BaseUrl" -ForegroundColor Yellow
    }
}

if (-not $SkipVerify) {
    if (-not (Test-Path $PyExe)) { throw ".venv-hub python을 찾을 수 없습니다: $PyExe" }
    Write-Host "[1/4] ruff check 및 pytest 검증 중..." -ForegroundColor Cyan
    & $PyExe -m ruff check src tests
    if ($LASTEXITCODE -ne 0) { throw "ruff check 실패" }

    & $PyExe -m pytest -o addopts="" tests -q
    if ($LASTEXITCODE -ne 0) { throw "pytest 실패" }
}

if (-not $SkipPush) {
    Write-Host "[2/4] Git 상태 확인 및 origin/$Branch 푸시..." -ForegroundColor Cyan
    $dirty = git status --porcelain
    if ($dirty) {
        if (-not $CommitMessage) {
            throw "커밋되지 않은 변경 사항이 있습니다. -CommitMessage를 지정하거나 먼저 커밋하세요."
        }
        git add -A
        git commit -m $CommitMessage
        if ($LASTEXITCODE -ne 0) { throw "git commit 실패" }
    }
    git push origin $Branch
    if ($LASTEXITCODE -ne 0) { throw "git push origin $Branch 실패" }
}

$Token = Resolve-AdminToken -Root $RepoRoot -TokenArg $AdminToken
$Headers = @{
    "Authorization" = "Bearer $Token"
    "User-Agent"    = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) NinetyNineOS-Deploy/3.0"
    "Accept"        = "application/json"
}

Write-Host "[3/4] 서버 PC 원격 업데이트 호출: POST $BaseUrl/api/hub/self-update" -ForegroundColor Cyan
$Body = @{ branch = $Branch; force_restart = [bool]$ForceRestart } | ConvertTo-Json -Compress
$Resp = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/hub/self-update" -Headers $Headers -ContentType "application/json" -Body $Body -TimeoutSec 30
Write-Host ("  응답: ok={0}, updated={1}, restarting={2}, before={3}, after={4}, msg={5}" -f $Resp.ok, $Resp.updated, $Resp.restarting, $Resp.before, $Resp.after, $Resp.message) -ForegroundColor Green

if ($Resp.restarting) {
    Write-Host "[4/4] 서버 PC 재기동 완료 대기 중 (최대 ${WaitHealthSec}초)..." -ForegroundColor Cyan
    Start-Sleep -Seconds 4
    $deadline = (Get-Date).AddSeconds($WaitHealthSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $Health = Invoke-RestMethod -Method Get -Uri "$BaseUrl/api/v3/health" -Headers $Headers -TimeoutSec 4
            if ($Health.ok) {
                Write-Host ("  [OK] 서버 정상 복구 (version={0}, env={1}, time={2})" -f $Health.version, $Health.env, $Health.server_time_kst) -ForegroundColor Green
                exit 0
            }
        } catch {}
        Start-Sleep -Seconds 2
    }
    throw "재기동 후 ${WaitHealthSec}초 내에 /api/v3/health 응답을 받지 못했습니다."
}
