param(
    [string]$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
    [string]$DataRoot = "C:\OS\data",
    [string]$BindHost = "0.0.0.0",
    [int]$Port = 8799,
    [string]$BackupMirrorDir = "",
    [switch]$RegisterStartupTask
)

$ErrorActionPreference = "Stop"
Set-Location $RepoDir

Write-Host "[1/3] Creating lightweight Hub virtual environment (Zero-Qt, Zero-GPU)..." -ForegroundColor Cyan
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    py -3.12 -m venv .venv
}

Write-Host "[2/3] Installing server-only dependencies from requirements-hub.txt..." -ForegroundColor Cyan
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\pip.exe install -r requirements-hub.txt
& .\.venv\Scripts\pip.exe install -e . --no-deps

Write-Host "[3/3] Ensuring data directories exist at $DataRoot..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $DataRoot | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path (Split-Path $DataRoot -Parent) "data_damine") | Out-Null

if ($RegisterStartupTask) {
    $Launcher = Join-Path $RepoDir "scripts\start_headless_hub.ps1"
    $TaskArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Launcher`" -DataRoot `"$DataRoot`" -BindHost `"$BindHost`" -Port $Port"
    if ($BackupMirrorDir) {
        $TaskArgs += " -BackupMirrorDir `"$BackupMirrorDir`""
    }
    $Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $TaskArgs
    $Trigger = New-ScheduledTaskTrigger -AtLogOn
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName "NinetyNineOS_24x7_Hub" -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
    Write-Host "Registered Windows Startup Task: NinetyNineOS_24x7_Hub (BindHost=$BindHost, BackupMirrorDir=$BackupMirrorDir)" -ForegroundColor Green
}

Write-Host "Laptop 24/7 Hub installation complete!" -ForegroundColor Green
