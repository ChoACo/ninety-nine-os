<#
.SYNOPSIS
    Supervisor loop for the LAN split-DNS forwarder.
#>
[CmdletBinding()]
param(
    [string]$V3Repo = "C:\OS\ninety-nine-os-v3",
    [string]$Domain = "os.ninety-nine-vintage.store",
    [string]$ServerLanIp = "192.168.219.105",
    [string]$Upstreams = "1.1.1.1,8.8.8.8",
    [int]$Port = 53
)

$ErrorActionPreference = "Stop"
$pyExe = Join-Path (Join-Path $V3Repo ".venv-hub") "Scripts\python.exe"
$logDir = Join-Path (Join-Path $V3Repo "logs") "lan_dns"
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$outLog = Join-Path $logDir "lan_dns_stdout.log"
$errLog = Join-Path $logDir "lan_dns_stderr.log"
$dnsLog = Join-Path $logDir "lan_dns.log"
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

Set-Location $V3Repo
while ($true) {
    try {
        if (-not (Test-Path -LiteralPath $pyExe)) { throw "Python venv not found: $pyExe" }

        # Clean up a stale lan_dns child that still owns the port; refuse unknown listeners.
        $owners = @()
        $eps = Get-NetUDPEndpoint -LocalPort $Port -ErrorAction SilentlyContinue
        if ($eps) { $owners = @($eps | Select-Object -ExpandProperty OwningProcess -Unique) }
        foreach ($owner in $owners) {
            if ($owner -and $owner -ne $PID) {
                $info = Get-CimInstance Win32_Process -Filter "ProcessId=$owner" -ErrorAction SilentlyContinue
                if ($info -and $info.CommandLine -and $info.CommandLine -match 'nnos\.v3_server\.lan_dns') {
                    Stop-Process -Id $owner -Force -ErrorAction SilentlyContinue
                    Start-Sleep -Milliseconds 500
                } else {
                    $name = if ($info) { $info.Name } else { "unknown" }
                    throw "Port $Port is already in use by PID $owner ($name)."
                }
            }
        }

        Rotate-IfLarge $outLog
        Rotate-IfLarge $errLog
        Rotate-IfLarge $dnsLog
        $startedAt = Get-Date
        Write-Host "[$($startedAt.ToString('yyyy-MM-dd HH:mm:ss'))] Starting LAN split-DNS on 0.0.0.0:${Port}..." -ForegroundColor Cyan
        $argLine = "-m nnos.v3_server.lan_dns --listen 0.0.0.0 --port $Port --domain `"$Domain`" --lan-ip `"$ServerLanIp`" --upstream `"$Upstreams`" --ttl 60 --timeout 2 --log-file `"$dnsLog`""
        $proc = Start-Process -FilePath $pyExe -ArgumentList $argLine `
            -WorkingDirectory $V3Repo `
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
        Write-Warning "LAN DNS exited (code=$exitCode, uptime=$([Math]::Round($ranSec, 1))s). Restarting in ${wait}s..."
        Start-Sleep -Seconds $wait
    } catch {
        Write-Warning "LAN DNS supervisor error: $($_.Exception.Message). Retrying in 10s..."
        Start-Sleep -Seconds 10
    }
}
