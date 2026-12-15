param(
    [string]$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
    [string]$DataRoot = "",
    [string]$BindHost = "0.0.0.0",
    [int]$Port = 8799,
    [string]$Stores = "ninety_nine,damine",
    [string]$Token = "",
    [string]$BackupMirrorDir = ""
)

$ErrorActionPreference = "Continue"
Set-Location $RepoDir

$PythonExe = Join-Path $RepoDir ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = "python"
}

$LogDir = Join-Path $RepoDir "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

if ($BackupMirrorDir) {
    $env:NNOS_GDRIVE_BACKUP_DIR = $BackupMirrorDir
}

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host " Ninety-Nine OS 24/7 Headless Hub Launcher" -ForegroundColor Cyan
Write-Host " Repo   : $RepoDir"
Write-Host " Listen : http://${BindHost}:${Port} (stores: $Stores)"
if ($DataRoot) {
    Write-Host " Data   : $DataRoot"
}
if ($BackupMirrorDir) {
    Write-Host " Backup : $BackupMirrorDir"
}
Write-Host "==================================================" -ForegroundColor Cyan

$BackoffSteps = @(5, 15, 30, 60)
$CrashStreak = 0

while ($true) {
    $StartTime = Get-Date
    $Stamp = $StartTime.ToString("yyyy-MM-dd HH:mm:ss")
    $ArgsList = @("-m", "nnos", "--headless", "--host", $BindHost, "--port", "$Port", "--stores", $Stores)
    if ($DataRoot) {
        $ArgsList += @("--data-root", $DataRoot)
    }
    if ($Token) {
        $ArgsList += @("--token", $Token)
    }
    if ($BackupMirrorDir) {
        $ArgsList += @("--backup-mirror-dir", $BackupMirrorDir)
    }

    Write-Host "[$Stamp] Starting headless hub..." -ForegroundColor Green
    & $PythonExe @ArgsList
    $Code = $LASTEXITCODE
    $Elapsed = ((Get-Date) - $StartTime).TotalSeconds

    if ($Code -eq 0 -or $Elapsed -ge 30) {
        $CrashStreak = 0
        $Delay = 5
    } else {
        $Idx = [Math]::Min($CrashStreak, $BackoffSteps.Length - 1)
        $Delay = $BackoffSteps[$Idx]
        $CrashStreak++
    }

    $EndStamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Write-Host "[$EndStamp] Hub exited with code $Code after $([Math]::Round($Elapsed, 1))s. Restarting in ${Delay}s..." -ForegroundColor Yellow
    Start-Sleep -Seconds $Delay
}
