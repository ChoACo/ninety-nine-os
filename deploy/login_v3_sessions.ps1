<#
.SYNOPSIS
    서버 PC 전용 Chrome 프로필 수동 로그인 도우미 (나인티나인/다미네 번장·밴드)
.EXAMPLE
    pwsh -ExecutionPolicy Bypass -File .\deploy\login_v3_sessions.ps1
#>
[CmdletBinding()]
param(
    [string]$NinetyNineRoot = "D:\OS\ninety-nine-os-v3\data",
    [string]$DamineRoot = "D:\OS\ninety-nine-os-v3\data_damine"
)

$chromePaths = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LocalAppData\Google\Chrome\Application\chrome.exe"
)
$chrome = $chromePaths | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $chrome) { throw "Chrome 실행 파일을 찾을 수 없습니다." }

$profiles = @(
    @{ Name = "나인티나인 번개장터"; Dir = (Join-Path $NinetyNineRoot "channels\bunjang\chrome_profile"); Url = "https://m.bunjang.co.kr" },
    @{ Name = "나인티나인 밴드 1";   Dir = (Join-Path $NinetyNineRoot "channels\band\chrome_default");    Url = "https://band.us" },
    @{ Name = "나인티나인 밴드 2";   Dir = (Join-Path $NinetyNineRoot "channels\band\chrome_slot2");      Url = "https://band.us" },
    @{ Name = "다미네 번개장터";     Dir = (Join-Path $DamineRoot "channels\bunjang\chrome_profile");     Url = "https://m.bunjang.co.kr" },
    @{ Name = "다미네 밴드 1";       Dir = (Join-Path $DamineRoot "channels\band\chrome_default");        Url = "https://band.us" }
)

foreach ($p in $profiles) {
    New-Item -ItemType Directory -Path $p.Dir -Force | Out-Null
    Write-Host "[로그인] $($p.Name) -> $($p.Dir)" -ForegroundColor Cyan
    Start-Process -FilePath $chrome -ArgumentList "--user-data-dir=`"$($p.Dir)`"", "--no-first-run", $p.Url -Wait
}
Write-Host "[DONE] 모든 채널 프로필 수동 로그인 점검 완료." -ForegroundColor Green
