<#
.SYNOPSIS
    서버 PC에 NinetyNineOS_v3_24x7_Hub Windows 작업 스케줄러를 등록합니다.
    (v3_server/self_update.py의 schtasks /run /tn NinetyNineOS_v3_24x7_Hub 자동 재기동과 연동)
.EXAMPLE
    pwsh -ExecutionPolicy Bypass -File .\deploy\install_v3_hub.ps1
#>
[CmdletBinding()]
param(
    [string]$V3Repo = "",
    [string]$TaskName = "NinetyNineOS_v3_24x7_Hub",
    [int]$Port = 8799
)

$ErrorActionPreference = "Stop"
if ([string]::IsNullOrWhiteSpace($V3Repo)) {
    $scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
    $V3Repo = Split-Path -Parent $scriptDir
}
$launcher = Join-Path $V3Repo "deploy\start_v3_hub.ps1"
if (-not (Test-Path $launcher)) { throw "start_v3_hub.ps1 없음: $launcher" }

$pwshCmd = Get-Command pwsh -ErrorAction SilentlyContinue
if ($pwshCmd) { $pwshExe = $pwshCmd.Source } else { $pwshExe = "powershell.exe" }

$action = New-ScheduledTaskAction -Execute $pwshExe `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`" -V3Repo `"$V3Repo`" -Port $Port" `
    -WorkingDirectory $V3Repo
$triggerLogon = New-ScheduledTaskTrigger -AtLogOn
$triggerBoot = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($triggerLogon, $triggerBoot) -Settings $settings -Force | Out-Null
$fwRuleName = "NinetyNineOS_v3_LAN_$Port"
$existingRule = Get-NetFirewallRule -DisplayName $fwRuleName -ErrorAction SilentlyContinue
if ($existingRule) {
    Remove-NetFirewallRule -DisplayName $fwRuleName -ErrorAction SilentlyContinue
}
New-NetFirewallRule -DisplayName $fwRuleName -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -RemoteAddress @("192.168.219.0/24", "127.0.0.1") -Profile Any -ErrorAction SilentlyContinue | Out-Null
Write-Host "[OK] 방화벽 규칙 '$fwRuleName' 등록 완료 (내부망 192.168.219.0/24 -> TCP $Port)." -ForegroundColor Green
Write-Host "[OK] 작업 스케줄러 '$TaskName' 등록 완료 (AtLogOn + crash-backoff 슈퍼바이저)." -ForegroundColor Green

try {
    $rebootAction = New-ScheduledTaskAction -Execute "shutdown.exe" -Argument '/r /t 15 /f /c "Ninety-Nine OS v3 daily 03:00 reboot"'
    $rebootTrigger = New-ScheduledTaskTrigger -Daily -At "03:00"
    $rebootSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
    Register-ScheduledTask -TaskName "NinetyNineOS_v3_Daily_Reboot" -Action $rebootAction -Trigger $rebootTrigger -Settings $rebootSettings -RunLevel Highest -Force -ErrorAction Stop | Out-Null
    Write-Host "[OK] 매일 03:00 자동 재부팅 작업(NinetyNineOS_v3_Daily_Reboot) 등록 완료." -ForegroundColor Green
} catch {
    Write-Warning "매일 03:00 자동 재부팅 등록 건너뜀(관리자 권한 필요): $_"
}
