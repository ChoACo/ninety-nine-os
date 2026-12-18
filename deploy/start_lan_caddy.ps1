<#
.SYNOPSIS
    Supervisor loop for the LAN-only Caddy HTTPS reverse proxy.
#>
[CmdletBinding()]
param(
    [string]$CaddyDir = "C:\ProgramData\NNOS\caddy",
    [string]$Caddyfile = "",
    [string]$TokenFile = ""
)

$ErrorActionPreference = "Stop"
if ([string]::IsNullOrWhiteSpace($Caddyfile)) { $Caddyfile = Join-Path $CaddyDir "Caddyfile" }
if ([string]::IsNullOrWhiteSpace($TokenFile)) { $TokenFile = Join-Path $CaddyDir "cloudflare.token" }
$caddyExe = Join-Path $CaddyDir "caddy.exe"
$logDir = Join-Path $CaddyDir "logs"
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$outLog = Join-Path $logDir "caddy_stdout.log"
$errLog = Join-Path $logDir "caddy_stderr.log"
$backoff = @(5, 15, 30, 60)
$failCount = 0

function Rotate-IfLarge([string]$LogPath, [int64]$MaxBytes = 5242880) {
    if (Test-Path -LiteralPath $LogPath) {
        $len = (Get-Item -LiteralPath $LogPath).Length
        if ($len -ge $MaxBytes) {
            $prev = "$LogPath.prev"
            if (Test-Path -LiteralPath $prev) { Remove-Item -LiteralPath $prev -Force -ErrorAction SilentlyContinue }
            Move-Item -LiteralPath $LogPath -Destination $prev -Force -ErrorAction SilentlyContinue
        }
    }
}

Set-Location $CaddyDir
while ($true) {
    try {
        if (-not (Test-Path -LiteralPath $caddyExe)) { throw "caddy.exe not found: $caddyExe" }
        if (-not (Test-Path -LiteralPath $Caddyfile)) { throw "Caddyfile not found: $Caddyfile" }
        if (-not (Test-Path -LiteralPath $TokenFile)) { throw "Cloudflare token file not found: $TokenFile" }
        $token = (Get-Content -LiteralPath $TokenFile -Raw -Encoding UTF8).Trim()
        if ([string]::IsNullOrWhiteSpace($token)) { throw "Cloudflare token file is empty: $TokenFile" }
        $env:CF_DNS_API_TOKEN = $token

        Rotate-IfLarge $outLog
        Rotate-IfLarge $errLog
        $startedAt = Get-Date
        Write-Host "[$($startedAt.ToString('yyyy-MM-dd HH:mm:ss'))] Starting Caddy LAN HTTPS..." -ForegroundColor Cyan
        $argLine = "run --config `"$Caddyfile`" --adapter caddyfile"
        $proc = Start-Process -FilePath $caddyExe -ArgumentList $argLine `
            -WorkingDirectory $CaddyDir `
            -RedirectStandardOutput $outLog `
            -RedirectStandardError $errLog `
            -PassThru -NoNewWindow
        while (-not $proc.HasExited) {
            Start-Sleep -Seconds 2
        }
        $exitCode = if ($null -ne $proc) { $proc.ExitCode } else { 1 }
        $ranSec = ((Get-Date) - $startedAt).TotalSeconds
        if ($ranSec -ge 120) {
            $failCount = 0
        } else {
            $failCount = [Math]::Min($failCount + 1, $backoff.Count - 1)
        }
        $wait = $backoff[$failCount]
        Write-Warning "Caddy exited (code=$exitCode, uptime=$([Math]::Round($ranSec, 1))s). Restarting in ${wait}s..."
        Start-Sleep -Seconds $wait
    } catch {
        Write-Warning "Caddy supervisor error: $($_.Exception.Message). Retrying in 10s..."
        Start-Sleep -Seconds 10
    }
}
