<#
.SYNOPSIS
    로컬 PC에서 서버 PC(192.168.219.105)로 WinRM/PSRemoting 접속해
    NinetyNineOS_v3_24x7_Hub 예약 작업을 실행하고 /api/v3/health 기동을 검증합니다.
.EXAMPLE
    powershell.exe -ExecutionPolicy Bypass -File .\deploy\remote_restart_v3_hub.ps1
#>
[CmdletBinding()]
param(
    [string]$ComputerName = "192.168.219.105",
    [string]$UserName = "나",
    [string]$TaskName = "NinetyNineOS_v3_24x7_Hub",
    [string]$HealthUrl = "https://os.ninety-nine-vintage.store/api/v3/health",
    [int]$TimeoutSec = 45
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# 비밀번호 없는 계정이면 빈 암호 SecureString 사용, 암호가 있으면 -Credential 프롬프트 대신 입력 가능
$emptyPass = New-Object System.Security.SecureString
$cred = New-Object System.Management.Automation.PSCredential($UserName, $emptyPass)

Write-Host "[1/3] $ComputerName ($UserName) 원격 schtasks /run /tn `"$TaskName`" 요청 중..." -ForegroundColor Cyan
$session = $null
try {
    $session = New-PSSession -ComputerName $ComputerName -Credential $cred -ErrorAction Stop
    $remoteOutput = Invoke-Command -Session $session -ScriptBlock {
        param([string]$tn)
        & schtasks /run /tn $tn 2>&1
    } -ArgumentList $TaskName
    Write-Host ($remoteOutput | Out-String).Trim() -ForegroundColor Gray
}
catch {
    Write-Warning "자동 빈 암호 접속에 실패했습니다: $($_.Exception.Message)"
    Write-Host "대화형 자격 증명 창으로 재시도합니다 (암호가 없으면 그대로 Enter)." -ForegroundColor Yellow
    $session = New-PSSession -ComputerName $ComputerName -Credential $UserName -ErrorAction Stop
    $remoteOutput = Invoke-Command -Session $session -ScriptBlock {
        param([string]$tn)
        & schtasks /run /tn $tn 2>&1
    } -ArgumentList $TaskName
    Write-Host ($remoteOutput | Out-String).Trim() -ForegroundColor Gray
}
finally {
    if ($session) {
        Remove-PSSession -Session $session -ErrorAction SilentlyContinue
    }
}

Write-Host "[2/3] 서버 재기동 및 헬스체크 대기 ($HealthUrl, 최대 ${TimeoutSec}s)..." -ForegroundColor Cyan
$deadline = (Get-Date).AddSeconds($TimeoutSec)
$healthy = $false
$lastErr = ""
$healthHeaders = @{
    "User-Agent" = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) NinetyNineOS-RemoteRestart/3.0"
    "Accept"     = "application/json"
}
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 2
    try {
        $resp = Invoke-RestMethod -Uri $HealthUrl -Headers $healthHeaders -TimeoutSec 5 -ErrorAction Stop
        if ($resp -and $resp.ok -eq $true) {
            $healthy = $true
            Write-Host "[3/3] [OK] v3 서버 정상 응답: version=$($resp.version) daemon=$($resp.daemon_attached) stores=$($resp.stores_ready)" -ForegroundColor Green
            break
        }
    }
    catch {
        $lastErr = $_.Exception.Message
    }
}

if (-not $healthy) {
    throw "헬스체크 시간 초과 (${TimeoutSec}s): $lastErr"
}
