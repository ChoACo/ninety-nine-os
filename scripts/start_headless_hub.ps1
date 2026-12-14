param(
    [string]$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
    [string]$DataRoot = "",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8799,
    [string]$Stores = "ninety_nine,damine",
    [string]$Token = ""
)

$ErrorActionPreference = "Continue"
Set-Location $RepoDir

$PythonExe = Join-Path $RepoDir ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = "python"
}

$LogDir = Join-Path $RepoDir "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host " Ninety-Nine OS 24/7 Headless Hub Launcher" -ForegroundColor Cyan
Write-Host " Repo   : $RepoDir"
Write-Host " Listen : http://${BindHost}:${Port} (stores: $Stores)"
if ($DataRoot) {
    Write-Host " Data   : $DataRoot"
}
Write-Host "==================================================" -ForegroundColor Cyan

while ($true) {
    $Stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $ArgsList = @("-m", "nnos", "--headless", "--host", $BindHost, "--port", "$Port", "--stores", $Stores)
    if ($DataRoot) {
        $ArgsList += @("--data-root", $DataRoot)
    }
    if ($Token) {
        $ArgsList += @("--token", $Token)
    }

    Write-Host "[$Stamp] Starting headless hub..." -ForegroundColor Green
    & $PythonExe @ArgsList
    $Code = $LASTEXITCODE
    $EndStamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Write-Host "[$EndStamp] Hub exited with code $Code. Restarting in 5 seconds..." -ForegroundColor Yellow
    Start-Sleep -Seconds 5
}
