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
Write-Host "[OK] 작업 스케줄러 '$TaskName' 등록 완료 (AtLogOn + crash-backoff 슈퍼바이저)." -ForegroundColor Green
