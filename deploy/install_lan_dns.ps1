<#
.SYNOPSIS
    Installs and starts the LAN split-DNS server on the Server PC.
.DESCRIPTION
    - Ensures dnslib is installed in .venv-hub
    - Registers the NinetyNineOS_LAN_DNS scheduled task
    - Opens inbound UDP/TCP 53 only from the LAN CIDR
    - Answers the canonical OS hostname with the Server PC LAN IP (A only)
    - Forwards all other hostnames to upstream resolvers
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\install_lan_dns.ps1
#>
[CmdletBinding()]
param(
    [string]$V3Repo = "",
    [string]$Domain = "os.ninety-nine-vintage.store",
    [string]$ServerLanIp = "192.168.219.105",
    [string]$Upstreams = "1.1.1.1,8.8.8.8",
    [string]$LanCidr = "192.168.219.0/24",
    [int]$Port = 53,
    [string]$TaskName = "NinetyNineOS_LAN_DNS",
    [int]$WaitReadySec = 30,
    [switch]$SkipStart
)

$ErrorActionPreference = "Stop"

function Assert-Administrator {
    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw "Administrator privileges are required to install the LAN DNS server."
    }
}

Assert-Administrator

if ([string]::IsNullOrWhiteSpace($V3Repo)) {
    $scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
    $V3Repo = Split-Path -Parent $scriptDir
}
$V3Repo = [IO.Path]::GetFullPath($V3Repo)
$pyExe = Join-Path (Join-Path $V3Repo ".venv-hub") "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $pyExe)) { throw "Python venv not found: $pyExe" }
$launcher = Join-Path (Join-Path $V3Repo "deploy") "start_lan_dns.ps1"
if (-not (Test-Path -LiteralPath $launcher)) { throw "LAN DNS launcher not found: $launcher" }

# --- Ensure dnslib ---
# Windows PowerShell 5.1 turns native stderr into a terminating error while
# $ErrorActionPreference is Stop, so keep EAP Continue around native probes/pip.
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    $probeOut = & $pyExe -c "import dnslib" 2>&1 | Out-String
    $probeCode = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEap
}
if ($probeCode -ne 0) {
    Write-Host "[1/4] Installing dnslib into .venv-hub..."
    $ErrorActionPreference = "Continue"
    try {
        $pipOut = & $pyExe -m pip install --disable-pip-version-check "dnslib>=0.9.25,<1" 2>&1 | Out-String
        $pipCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($pipCode -ne 0) {
        throw "Failed to install dnslib into .venv-hub (exit=$pipCode): $($pipOut.Trim())"
    }
    $ErrorActionPreference = "Continue"
    try {
        $probeOut = & $pyExe -c "import dnslib" 2>&1 | Out-String
        $probeCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($probeCode -ne 0) { throw "dnslib import still fails after installation: $($probeOut.Trim())" }
} else {
    Write-Host "[1/4] dnslib already available in .venv-hub."
}

# --- Firewall: inbound UDP/TCP 53 from LAN CIDR only ---
foreach ($proto in @("UDP", "TCP")) {
    $fwName = "${TaskName}_${proto}"
    $existingFw = Get-NetFirewallRule -DisplayName $fwName -ErrorAction SilentlyContinue
    if ($existingFw) { $existingFw | Remove-NetFirewallRule -ErrorAction SilentlyContinue }
    New-NetFirewallRule -DisplayName $fwName -Direction Inbound -Action Allow -Protocol $proto -LocalPort $Port -RemoteAddress @($LanCidr) -Profile Any | Out-Null
}
Write-Host "[2/4] Firewall rules set (UDP/TCP $Port from $LanCidr)."

# --- Scheduled task ---
$psExe = "powershell.exe"
$pwshCmd = Get-Command pwsh -ErrorAction SilentlyContinue
if ($pwshCmd) { $psExe = $pwshCmd.Source }
$argLine = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`" -V3Repo `"$V3Repo`" -Domain `"$Domain`" -ServerLanIp `"$ServerLanIp`" -Upstreams `"$Upstreams`" -Port $Port"
$action = New-ScheduledTaskAction -Execute $psExe -Argument $argLine -WorkingDirectory $V3Repo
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
Write-Host "[3/4] Scheduled task '$TaskName' registered."

if (-not $SkipStart) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    $stale = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -and $_.CommandLine -match 'nnos\.v3_server\.lan_dns'
    })
    foreach ($p in $stale) {
        if ($p.ProcessId -and $p.ProcessId -ne $PID) {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }
    Start-Sleep -Milliseconds 700
    Start-ScheduledTask -TaskName $TaskName
    $deadline = (Get-Date).AddSeconds($WaitReadySec)
    $listening = $false
    while ((Get-Date) -lt $deadline) {
        if (Get-NetUDPEndpoint -LocalPort $Port -ErrorAction SilentlyContinue) {
            $listening = $true
            break
        }
        Start-Sleep -Seconds 1
    }
    if (-not $listening) {
        throw "LAN DNS did not start listening on UDP $Port within ${WaitReadySec}s. Check $(Join-Path (Join-Path $V3Repo 'logs') 'lan_dns')."
    }

    # --- Verify local answer + NODATA for AAAA via real UDP query to 127.0.0.1 ---
    $verifyPy = Join-Path ([IO.Path]::GetTempPath()) ("nnos-dns-verify-" + [Guid]::NewGuid().ToString("N") + ".py")
    $verifyScript = @"
from dnslib import DNSQuestion, DNSRecord
v4 = DNSRecord.parse(DNSRecord.question(r'''$Domain''', 'A').send('127.0.0.1', $Port, timeout=4))
a4 = [str(rr.rdata) for rr in v4.rr if int(rr.rtype) == 1]
assert r'''$ServerLanIp''' in a4, a4
v6 = DNSRecord.parse(DNSRecord(q=DNSQuestion(r'''$Domain''', 28)).send('127.0.0.1', $Port, timeout=4))
assert int(v6.header.rcode) == 0 and len(v6.rr) == 0, (v6.header.rcode, len(v6.rr))
https = DNSRecord.parse(DNSRecord(q=DNSQuestion(r'''$Domain''', 65)).send('127.0.0.1', $Port, timeout=4))
assert int(https.header.rcode) == 0 and len(https.rr) == 0, (https.header.rcode, len(https.rr))
print('DNS_VERIFY_OK')
"@
    [IO.File]::WriteAllText($verifyPy, $verifyScript, (New-Object System.Text.UTF8Encoding($false)))
    try {
        $ErrorActionPreference = "Continue"
        try {
            $out = & $pyExe $verifyPy 2>&1 | Out-String
            $verifyExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($verifyExit -ne 0 -or $out -notmatch 'DNS_VERIFY_OK') {
            throw "LAN DNS verification failed (exit=$verifyExit): $($out.Trim())"
        }
    } finally {
        Remove-Item -LiteralPath $verifyPy -Force -ErrorAction SilentlyContinue
    }
    Write-Host "[4/4] LAN DNS started and verified on 127.0.0.1:$Port."
}

Write-Host "[OK] LAN split-DNS installed. Logs: $(Join-Path (Join-Path $V3Repo 'logs') 'lan_dns')" -ForegroundColor Green
