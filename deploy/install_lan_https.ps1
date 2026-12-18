<#
.SYNOPSIS
    Installs and starts the LAN-only Caddy HTTPS reverse proxy on the Server PC.
.DESCRIPTION
    - Downloads the custom Caddy build with github.com/caddy-dns/cloudflare
    - Stores the Cloudflare API token in a restricted file (never printed)
    - Issues a public certificate via ACME DNS-01 (Let's Encrypt / ZeroSSL)
    - Proxies https://os.ninety-nine-vintage.store -> 127.0.0.1:8799
    - Opens inbound TCP 443 only from the LAN CIDR
    - Registers the NinetyNineOS_LAN_Caddy scheduled task
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\install_lan_https.ps1 -CloudflareToken "<token>"
#>
[CmdletBinding()]
param(
    [string]$V3Repo = "",
    [string]$Domain = "os.ninety-nine-vintage.store",
    [string]$InstallDir = "C:\ProgramData\NNOS\caddy",
    [string]$TokenFile = "",
    [string]$CloudflareToken = "",
    [string]$TaskName = "NinetyNineOS_LAN_Caddy",
    [string]$LanCidr = "192.168.219.0/24",
    [string]$Upstream = "127.0.0.1:8799",
    [int]$WaitReadySec = 120,
    [switch]$SkipDownload,
    [switch]$SkipStart
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Assert-Administrator {
    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw "Administrator privileges are required to install the LAN HTTPS proxy."
    }
}

function Read-KeyFromEnvFile([string]$Path, [string[]]$Keys) {
    if (-not (Test-Path -LiteralPath $Path)) { return "" }
    foreach ($line in (Get-Content -LiteralPath $Path -Encoding UTF8)) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') {
            $name = $Matches[1]
            $value = $Matches[2].Trim().Trim('"').Trim("'")
            if (($Keys -contains $name) -and $value) { return $value }
        }
    }
    return ""
}

function Protect-TokenFile([string]$Path) {
    $acl = Get-Acl -LiteralPath $Path
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($rule in @($acl.Access)) {
        [void]$acl.RemoveAccessRule($rule)
    }
    $currentSid = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $adminsSid = New-Object Security.Principal.SecurityIdentifier("S-1-5-32-544")
    $systemSid = New-Object Security.Principal.SecurityIdentifier("S-1-5-18")
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    foreach ($sid in @($currentSid, $adminsSid, $systemSid)) {
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($sid, [System.Security.AccessControl.FileSystemRights]::FullControl, $allow)))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Protect-Directory([string]$Path) {
    $acl = Get-Acl -LiteralPath $Path
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($rule in @($acl.Access)) {
        [void]$acl.RemoveAccessRule($rule)
    }
    $currentSid = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $adminsSid = New-Object Security.Principal.SecurityIdentifier("S-1-5-32-544")
    $systemSid = New-Object Security.Principal.SecurityIdentifier("S-1-5-18")
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    $inherit = [System.Security.AccessControl.InheritanceFlags]"ContainerInherit,ObjectInherit"
    foreach ($sid in @($currentSid, $adminsSid, $systemSid)) {
        $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(
            $sid, [System.Security.AccessControl.FileSystemRights]::FullControl, $inherit,
            [System.Security.AccessControl.PropagationFlags]::None, $allow)))
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Redact-Secret([string]$Text, [string]$Secret) {
    if ([string]::IsNullOrEmpty($Text) -or [string]::IsNullOrEmpty($Secret)) { return $Text }
    return $Text.Replace($Secret, "[REDACTED]")
}

function Get-CaddyModules([string]$Exe) {
    # Windows PowerShell 5.1: native stderr becomes terminating under EAP Stop.
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & $Exe list-modules 2>&1 | Out-String
        $code = $LASTEXITCODE
        if ($code -ne 0) { return "" }
        return $output
    } catch {
        return ""
    } finally {
        $ErrorActionPreference = $prev
    }
}

Assert-Administrator

if ([string]::IsNullOrWhiteSpace($V3Repo)) {
    $scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
    $V3Repo = Split-Path -Parent $scriptDir
}
$V3Repo = [IO.Path]::GetFullPath($V3Repo)
$InstallDir = [IO.Path]::GetFullPath($InstallDir)
if ([string]::IsNullOrWhiteSpace($TokenFile)) {
    $TokenFile = Join-Path $InstallDir "cloudflare.token"
}
$TokenFile = [IO.Path]::GetFullPath($TokenFile)
$templatePath = Join-Path (Join-Path $V3Repo "deploy") "Caddyfile.lan"
$launcher = Join-Path (Join-Path $V3Repo "deploy") "start_lan_caddy.ps1"
if (-not (Test-Path -LiteralPath $templatePath)) { throw "Caddyfile template not found: $templatePath" }
if (-not (Test-Path -LiteralPath $launcher)) { throw "Caddy launcher not found: $launcher" }

# --- Resolve Cloudflare API token without printing it ---
$token = $CloudflareToken
if ([string]::IsNullOrWhiteSpace($token)) { $token = $env:CF_DNS_API_TOKEN }
if ([string]::IsNullOrWhiteSpace($token)) { $token = $env:CLOUDFLARE_API_TOKEN }
if ([string]::IsNullOrWhiteSpace($token) -and (Test-Path -LiteralPath $TokenFile)) {
    $token = (Get-Content -LiteralPath $TokenFile -Raw -Encoding UTF8)
}
if ([string]::IsNullOrWhiteSpace($token)) {
    $envFile = Join-Path $V3Repo ".env.prod"
    $token = Read-KeyFromEnvFile $envFile @("CF_DNS_API_TOKEN", "CLOUDFLARE_API_TOKEN", "CF_API_TOKEN")
}
if ([string]::IsNullOrWhiteSpace($token)) {
    throw ("Cloudflare API token is required (Zone:Read + DNS:Edit for the zone). " +
        "Provide -CloudflareToken, set CF_DNS_API_TOKEN, or place it in $TokenFile.")
}
$token = $token.Trim()

# --- Prepare install directory and token file ---
New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
Protect-Directory $InstallDir
New-Item -ItemType Directory -Path (Join-Path $InstallDir "data") -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $InstallDir "logs") -Force | Out-Null
if (Test-Path -LiteralPath $TokenFile) { Remove-Item -LiteralPath $TokenFile -Force }
[IO.File]::WriteAllText($TokenFile, $token, (New-Object System.Text.UTF8Encoding($false)))
Protect-TokenFile $TokenFile
$env:CF_DNS_API_TOKEN = $token

# --- Download / verify custom Caddy with Cloudflare DNS plugin ---
$caddyExe = Join-Path $InstallDir "caddy.exe"
$existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$needDownload = $true
if (Test-Path -LiteralPath $caddyExe) {
    $existingModules = Get-CaddyModules $caddyExe
    if ($existingModules -match 'dns\.providers\.cloudflare') { $needDownload = $false }
}
if ($SkipDownload) {
    if (-not (Test-Path -LiteralPath $caddyExe)) { throw "caddy.exe not found: $caddyExe" }
    $needDownload = $false
}
if ($needDownload) {
    Write-Host "[1/5] Downloading custom Caddy with caddy-dns/cloudflare..."
    if ($existingTask) { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue }
    Get-Process -Name "caddy" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 500
    $arch = if ($env:PROCESSOR_ARCHITECTURE -eq "ARM64") { "arm64" } else { "amd64" }
    $url = "https://caddyserver.com/api/download?os=windows&arch=$arch&p=github.com/caddy-dns/cloudflare"
    $tmpId = [Guid]::NewGuid().ToString("N")
    $tmpFile = Join-Path ([IO.Path]::GetTempPath()) "nnos-caddy-$tmpId.zip"
    $tmpDir = Join-Path ([IO.Path]::GetTempPath()) "nnos-caddy-$tmpId"
    New-Item -ItemType Directory -Path $tmpDir -Force | Out-Null
    try {
        Invoke-WebRequest -Uri $url -OutFile $tmpFile -UseBasicParsing -TimeoutSec 300
        # caddyserver.com may return either a raw caddy.exe (MZ) or a zip archive.
        $magic = New-Object byte[] 2
        $magicLen = 0
        $fs = [IO.File]::OpenRead($tmpFile)
        try { $magicLen = $fs.Read($magic, 0, 2) } finally { $fs.Close() }
        if ($magicLen -eq 2 -and $magic[0] -eq 0x4D -and $magic[1] -eq 0x5A) {
            Copy-Item -LiteralPath $tmpFile -Destination $caddyExe -Force
        } else {
            Expand-Archive -LiteralPath $tmpFile -DestinationPath $tmpDir -Force
            $found = Get-ChildItem -LiteralPath $tmpDir -Recurse -File -Filter "caddy.exe" | Select-Object -First 1
            if (-not $found) { throw "caddy.exe was not found in the downloaded archive." }
            Copy-Item -LiteralPath $found.FullName -Destination $caddyExe -Force
        }
    } finally {
        Remove-Item -LiteralPath $tmpFile -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    $modules = Get-CaddyModules $caddyExe
    if ($modules -notmatch 'dns\.providers\.cloudflare') {
        throw "Downloaded Caddy binary does not include the dns.providers.cloudflare module."
    }
} else {
    Write-Host "[1/5] Using existing Caddy binary: $caddyExe"
}

# --- Render Caddyfile ---
$installFwd = $InstallDir.Replace("\", "/").TrimEnd("/")
$template = Get-Content -LiteralPath $templatePath -Raw -Encoding UTF8
$rendered = $template
$defaultRoot = "C:/ProgramData/NNOS/caddy"
if ($installFwd -ne $defaultRoot) { $rendered = $rendered.Replace($defaultRoot, $installFwd) }
if ($Domain -ne "os.ninety-nine-vintage.store") {
    $rendered = $rendered.Replace("https://os.ninety-nine-vintage.store", "https://$Domain")
}
if ($Upstream -ne "127.0.0.1:8799") {
    $rendered = $rendered.Replace("127.0.0.1:8799", $Upstream)
}
$caddyfile = Join-Path $InstallDir "Caddyfile"
[IO.File]::WriteAllText($caddyfile, $rendered, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "[2/5] Rendered Caddyfile: $caddyfile"

# --- Validate Caddyfile ---
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    $valOut = & $caddyExe validate --config $caddyfile --adapter caddyfile 2>&1 | Out-String
    $valExit = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEap
}
if ($valExit -ne 0) {
    throw "Caddy config validation failed: $(Redact-Secret $valOut $token)"
}
Write-Host "[3/5] Caddyfile validation passed."

# --- Firewall: inbound TCP 443 from LAN CIDR only ---
$fwName = "NinetyNineOS_LAN_HTTPS_443"
$existingFw = Get-NetFirewallRule -DisplayName $fwName -ErrorAction SilentlyContinue
if ($existingFw) { $existingFw | Remove-NetFirewallRule -ErrorAction SilentlyContinue }
New-NetFirewallRule -DisplayName $fwName -Direction Inbound -Action Allow -Protocol TCP -LocalPort 443 -RemoteAddress @($LanCidr) -Profile Any | Out-Null
Write-Host "[4/5] Firewall rule '$fwName' set (TCP 443 from $LanCidr)."

# --- Scheduled task ---
$psExe = "powershell.exe"
$pwshCmd = Get-Command pwsh -ErrorAction SilentlyContinue
if ($pwshCmd) { $psExe = $pwshCmd.Source }
$argLine = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`" -CaddyDir `"$InstallDir`" -Caddyfile `"$caddyfile`" -TokenFile `"$TokenFile`""
$action = New-ScheduledTaskAction -Execute $psExe -Argument $argLine -WorkingDirectory $InstallDir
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
Write-Host "[5/5] Scheduled task '$TaskName' registered."

if (-not $SkipStart) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Get-Process -Name "caddy" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 500
    Start-ScheduledTask -TaskName $TaskName
    $deadline = (Get-Date).AddSeconds(45)
    $listening = $false
    while ((Get-Date) -lt $deadline) {
        if (Get-NetTCPConnection -LocalPort 443 -State Listen -ErrorAction SilentlyContinue) {
            $listening = $true
            break
        }
        Start-Sleep -Seconds 1
    }
    if (-not $listening) {
        throw "Caddy did not listen on TCP 443 within 45s. Check logs in $(Join-Path $InstallDir 'logs')."
    }
    if ($WaitReadySec -gt 0) {
        $curlExe = Join-Path $env:SystemRoot "System32\curl.exe"
        if (-not (Test-Path -LiteralPath $curlExe)) { $curlExe = "curl.exe" }
        $ready = $false
        $readyDeadline = (Get-Date).AddSeconds($WaitReadySec)
        $lastErr = ""
        while ((Get-Date) -lt $readyDeadline) {
            $ErrorActionPreference = "Continue"
            try {
                $probeOut = & $curlExe -sS --max-time 8 --resolve "${Domain}:443:127.0.0.1" -A "Mozilla/5.0 NinetyNineOS-LAN-Installer" -o NUL -w "%{http_code}" "https://$Domain/api/client/access-check" 2>&1 | Out-String
                $probeExit = $LASTEXITCODE
            } finally {
                $ErrorActionPreference = $prevEap
            }
            if ($probeExit -eq 0 -and $probeOut.Trim() -eq "200") {
                $ready = $true
                break
            }
            $lastErr = ($probeOut | Out-String).Trim()
            Start-Sleep -Seconds 3
        }
        if (-not $ready) {
            $logTail = ""
            $grepLog = Join-Path (Join-Path $InstallDir "logs") "caddy.log"
            if (Test-Path -LiteralPath $grepLog) {
                $logTail = (Get-Content -LiteralPath $grepLog -Tail 12 -Encoding UTF8 -ErrorAction SilentlyContinue | Out-String).Trim()
            }
            throw ("LAN HTTPS certificate/endpoint did not become ready within ${WaitReadySec}s. " +
                "Last probe: $lastErr. Redacted log tail: $(Redact-Secret $logTail $token)")
        }
        Write-Host "[OK] https://$Domain is serving a trusted certificate on local TCP 443."
    }
}

Write-Host "[OK] LAN HTTPS proxy installed. Logs: $(Join-Path $InstallDir 'logs')" -ForegroundColor Green
