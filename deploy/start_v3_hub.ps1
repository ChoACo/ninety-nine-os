<#
.SYNOPSIS
    Ninety-Nine OS v3 서버 PC 24x7 자동 재시작(Crash-Backoff) 슈퍼바이저 런처
.EXAMPLE
    pwsh -ExecutionPolicy Bypass -File .\deploy\start_v3_hub.ps1
#>
[CmdletBinding()]
param(
    [string]$V3Repo = "",
    [string]$EnvFile = "",
    [string]$BindHost = "0.0.0.0",
    [int]$Port = 8799
)

$ErrorActionPreference = "Stop"
if ([string]::IsNullOrWhiteSpace($V3Repo)) {
    $scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
    $V3Repo = Split-Path -Parent $scriptDir
}
if (-not $EnvFile) { $EnvFile = Join-Path $V3Repo ".env.prod" }
$PyExe = Join-Path $V3Repo ".venv-hub\Scripts\python.exe"
if (-not (Test-Path $PyExe)) { throw ".venv-hub python.exe 없음: $PyExe" }
if (-not (Test-Path $EnvFile)) { throw ".env.prod 없음: $EnvFile (deploy\.env.prod.example 참고)" }

$logDir = Join-Path $V3Repo "logs"
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$stdoutLog = Join-Path $logDir "v3_stdout.log"
$stderrLog = Join-Path $logDir "v3_stderr.log"

$env:NNOS_SUPERVISOR_MANAGED = "1"
$backoffSec = @(5, 15, 30, 60)
$failCount = 0

function Rotate-IfLarge([string]$LogPath, [int64]$MaxBytes = 5242880) {
    if (Test-Path $LogPath) {
        $len = (Get-Item $LogPath).Length
        if ($len -ge $MaxBytes) {
            $prev = "$LogPath.prev"
            if (Test-Path $prev) { Remove-Item $prev -Force -ErrorAction SilentlyContinue }
            Move-Item -Path $LogPath -Destination $prev -Force -ErrorAction SilentlyContinue
        }
    }
}

Set-Location $V3Repo
while ($true) {
    try {
        $busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        if ($busy) {
            for ($w = 0; $w -lt 8; $w++) {
                Start-Sleep -Milliseconds 500
                $busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
                if (-not $busy) { break }
            }
        }
        if ($busy) {
            $stalePids = $busy | Select-Object -ExpandProperty OwningProcess -Unique
            foreach ($sp in $stalePids) {
                if ($sp -and $sp -gt 0 -and $sp -ne $PID) {
                    Write-Warning "Port $Port still bound by stale PID=$sp. Stopping stale listener..."
                    Stop-Process -Id $sp -Force -ErrorAction SilentlyContinue
                }
            }
            Start-Sleep -Milliseconds 800
        }

        Rotate-IfLarge $stdoutLog
        Rotate-IfLarge $stderrLog

        $startedAt = Get-Date
        Write-Host "[$($startedAt.ToString('yyyy-MM-dd HH:mm:ss'))] Starting nnos.v3_server on ${BindHost}:${Port}..." -ForegroundColor Cyan
        $proc = Start-Process -FilePath $PyExe `
            -ArgumentList "-m", "nnos.v3_server", "--env-file", $EnvFile, "--host", $BindHost, "--port", "$Port" `
            -WorkingDirectory $V3Repo `
            -RedirectStandardOutput $stdoutLog `
            -RedirectStandardError $stderrLog `
            -PassThru -NoNewWindow

        while (-not $proc.HasExited) {
            Start-Sleep -Seconds 2
        }

        $exitCode = if ($null -ne $proc) { $proc.ExitCode } else { 1 }
        $ranSec = ((Get-Date) - $startedAt).TotalSeconds
        if ($exitCode -eq 0 -or $exitCode -eq 42) {
            $failCount = 0
            $wait = 1
            Write-Host "nnos.v3_server clean/self-update exit (code=$exitCode). Restarting in ${wait}s..." -ForegroundColor Yellow
            Start-Sleep -Seconds $wait
            continue
        }
        if ($ranSec -ge 120) {
            $failCount = 0
        } else {
            $failCount = [Math]::Min($failCount + 1, $backoffSec.Count - 1)
        }
        $wait = $backoffSec[$failCount]
        $ranFmt = "{0:N1}" -f $ranSec
        Write-Warning "nnos.v3_server exited (code=$exitCode, uptime=${ranFmt}s). Restarting in ${wait}s..."
        Start-Sleep -Seconds $wait
    } catch {
        Write-Warning $_
        Start-Sleep -Seconds 5
    }
}
