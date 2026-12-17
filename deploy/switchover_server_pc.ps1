<#
.SYNOPSIS
    서버 PC(노트북) 무중단 Blue-Green 스위치오버 스크립트 (8800 사전검증 -> 8799 교체)
.EXAMPLE
    pwsh -ExecutionPolicy Bypass -File .\deploy\switchover_server_pc.ps1
#>
[CmdletBinding()]
param(
    [string]$V3Repo = "D:\OS\ninety-nine-os-v3",
    [string]$EnvFile = "D:\OS\ninety-nine-os-v3\.env.prod",
    [int]$TestPort = 8800,
    [int]$LivePort = 8799,
    [string]$TaskName = "NinetyNineOS_v3_24x7_Hub",
    [switch]$ForceDuringClosing
)

$ErrorActionPreference = "Stop"

# 1. 다미네 21시/22시 마감 시간대 교체 차단 가드
$now = Get-Date
$mins = $now.Hour * 60 + $now.Minute
$in2100 = ($mins -ge (20 * 60 + 30) -and $mins -le (21 * 60 + 30))
$in2200 = ($mins -ge (21 * 60 + 55) -and $mins -le (22 * 60 + 5))
if (-not $ForceDuringClosing -and ($in2100 -or $in2200)) {
    throw "다미네 21:00/22:00 마감 보호 시간대에는 스위치오버를 중단합니다. 마감 후 실행하세요."
}

$venvPy = Join-Path $V3Repo ".venv-hub\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { throw ".venv-hub 없음: $venvPy" }
if (-not (Test-Path $EnvFile)) { throw ".env.prod 없음: $EnvFile (deploy\.env.prod.example 참고)" }

# 2. 임시 포트(8800) 사전 검증 (기존 8799는 계속 무중단 가동)
Write-Host "[1/3] 임시 포트 $TestPort 에서 v3 서버 사전 검증 중..." -ForegroundColor Cyan
$testProc = Start-Process -FilePath $venvPy `
    -ArgumentList "-m", "nnos.v3_server", "--env-file", $EnvFile, "--host", "127.0.0.1", "--port", "$TestPort" `
    -WorkingDirectory $V3Repo -PassThru -NoNewWindow

try {
    $ok = $false
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 400
        try {
            $h = Invoke-RestMethod -Uri "http://127.0.0.1:$TestPort/api/v3/health" -TimeoutSec 2
            if ($h.ok) { $ok = $true; break }
        } catch {}
    }
    if (-not $ok) { throw "사전 검증 실패: 기존 $LivePort 서버는 그대로 유지됩니다." }
    $st = Invoke-RestMethod -Uri "http://127.0.0.1:$TestPort/api/v3/stores" -TimeoutSec 3
    Write-Host "  [OK] 사전 검증 통과 (스토어 $($st.stores.Count)개 정상)" -ForegroundColor Green
}
finally {
    if ($testProc -and -not $testProc.HasExited) { Stop-Process -Id $testProc.Id -Force }
}

# 3. 기존 8799 점유 프로세스 및 슈퍼바이저 중지 후 v3를 8799로 기동
Write-Host "[2/3] 기존 $LivePort 서버 및 예약 작업 중지 후 v3 서버($LivePort) 기동..." -ForegroundColor Cyan
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$listeners = Get-NetTCPConnection -LocalPort $LivePort -State Listen -ErrorAction SilentlyContinue
foreach ($conn in $listeners) {
    Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 2

$taskExists = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($taskExists) {
    Start-ScheduledTask -TaskName $TaskName
} else {
    $logDir = Join-Path $V3Repo "logs"
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    Start-Process -FilePath $venvPy `
        -ArgumentList "-m", "nnos.v3_server", "--env-file", $EnvFile, "--port", "$LivePort" `
        -WorkingDirectory $V3Repo `
        -RedirectStandardOutput (Join-Path $logDir "v3_stdout.log") `
        -RedirectStandardError (Join-Path $logDir "v3_stderr.log") `
        -WindowStyle Hidden
}

Write-Host "[3/3] 라이브 $LivePort 포트 최종 헬스체크..." -ForegroundColor Cyan
$liveOk = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 400
    try {
        $lh = Invoke-RestMethod -Uri "http://127.0.0.1:$LivePort/api/v3/health" -TimeoutSec 2
        if ($lh.ok) { $liveOk = $true; break }
    } catch {}
}
if (-not $liveOk) {
    throw "라이브 $LivePort 기동 실패! 즉시 deploy\rollback_to_v2.ps1 를 실행하세요."
}
Write-Host "[DONE] v3 서버가 $LivePort 포트에서 정상 가동 중입니다." -ForegroundColor Green