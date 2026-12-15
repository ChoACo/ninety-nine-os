param(
    [string]$DataRoot = "C:\OS\data",
    [string]$DamineRoot = "C:\OS\data_damine"
)

$ChromeCandidates = @(
    "C:\Program Files\Google\Chrome\Application\chrome.exe",
    "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
)
$ChromeExe = $ChromeCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $ChromeExe) {
    Write-Error "Chrome executable not found. Please install Google Chrome first."
    exit 1
}

$Targets = @(
    @{ Id = "1"; Label = "나인티나인 - 번개장터 (default)"; Dir = "$DataRoot\profiles\bunjang\default\chrome-profile"; Url = "https://m.bunjang.co.kr/" },
    @{ Id = "2"; Label = "나인티나인 - 네이버밴드 계정 1 (default)"; Dir = "$DataRoot\profiles\band\default\chrome-profile"; Url = "https://band.us/" },
    @{ Id = "3"; Label = "나인티나인 - 네이버밴드 계정 2 (slot2)"; Dir = "$DataRoot\profiles\band\slot2\chrome-profile"; Url = "https://band.us/" },
    @{ Id = "4"; Label = "다미네옷가게 - 번개장터 (default)"; Dir = "$DamineRoot\profiles\bunjang\default\chrome-profile"; Url = "https://m.bunjang.co.kr/" },
    @{ Id = "5"; Label = "다미네옷가게 - 네이버밴드 계정 1 (default)"; Dir = "$DamineRoot\profiles\band\default\chrome-profile"; Url = "https://band.us/" },
    @{ Id = "6"; Label = "다미네옷가게 - 네이버밴드 계정 2 (slot2)"; Dir = "$DamineRoot\profiles\band\slot2\chrome-profile"; Url = "https://band.us/" }
)

while ($true) {
    Write-Host ""
    Write-Host "=== 노트북 24시간 서버 전용 크롬 세션 로그인 ===" -ForegroundColor Cyan
    foreach ($t in $Targets) {
        Write-Host ("  [{0}] {1}" -f $t.Id, $t.Label)
    }
    Write-Host "  [0] 종료" -ForegroundColor DarkGray
    $choice = Read-Host "로그인할 계정 번호를 선택하세요 (로그인 완료 후 크롬 창을 닫으면 세션이 저장됩니다)"
    if ($choice -eq "0" -or [string]::IsNullOrWhiteSpace($choice)) {
        break
    }
    $sel = $Targets | Where-Object { $_.Id -eq $choice.Trim() } | Select-Object -First 1
    if (-not $sel) {
        Write-Host "잘못된 번호입니다." -ForegroundColor Yellow
        continue
    }
    New-Item -ItemType Directory -Force -Path $sel.Dir | Out-Null
    Write-Host ("실행 중: {0} -> {1}" -f $sel.Label, $sel.Dir) -ForegroundColor Green
    & $ChromeExe "--user-data-dir=$($sel.Dir)" "--no-first-run" "--no-default-browser-check" $sel.Url
}
