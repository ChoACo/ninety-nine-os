<#
.SYNOPSIS
    긴급 10초 롤백 스크립트 (v3 중지 -> 기존 v2.5 Headless Hub 재기동)
.EXAMPLE
    pwsh -ExecutionPolicy Bypass -File .\deploy\rollback_to_v2.ps1
#>
[CmdletBinding()]
param(
    [string]$LegacyRepo = "D:\OS\ninety-nine-os",
    [int]$LivePort = 8799,
    [string]$TaskName = "NinetyNineOS_v3_24x7_Hub"
)

$ErrorActionPreference = "Stop"

Write-Host "[ROLLBACK] 예약 작업($TaskName) 및 $LivePort 포트 v3 서버 중지 중..." -ForegroundColor Yellow
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$listeners = Get-NetTCPConnection -LocalPort $LivePort -State Listen -ErrorAction SilentlyContinue
foreach ($conn in $listeners) {
    Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 1

$legacyPy = Join-Path $LegacyRepo ".venv\Scripts\python.exe"
if (-not (Test-Path $legacyPy)) {
    $legacyPy = Join-Path $LegacyRepo ".venv-hub\Scripts\python.exe"
}
if (-not (Test-Path $legacyPy)) {
    throw "기존 v2 가상환경 Python을 찾을 수 없습니다: $LegacyRepo"
}

Write-Host "[ROLLBACK] 기존 v2.5 Headless Hub 재기동 중 ($LivePort)..." -ForegroundColor Yellow
Start-Process -FilePath $legacyPy `
    -ArgumentList "-m", "nnos.hub.cli", "--host", "0.0.0.0", "--port", "$LivePort" `
    -WorkingDirectory $LegacyRepo `
    -WindowStyle Hidden

Write-Host "[DONE] v2.5 롤백 기동 명령 완료. http://127.0.0.1:$LivePort/api/health 를 확인하세요." -ForegroundColor Green