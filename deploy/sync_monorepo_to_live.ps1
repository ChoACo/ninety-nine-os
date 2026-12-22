<#
.SYNOPSIS
    Sync ninety-nine-os-v3 monorepo (os-main + os-server) into live local directories.
    100% Windows PowerShell 5.1 compatible (no PS7 operators).
#>
[CmdletBinding()]
param(
    [string]$MonorepoRoot = "D:\OS\ninety-nine-os-v3",
    [string]$LiveMainRoot = "D:\OS\os-main",
    [string]$LiveServerRoot = "D:\OS\os-server",
    [string]$BaseCommit = "d8e25b9",
    [switch]$InstallSharedPkg
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path (Join-Path $MonorepoRoot ".git"))) {
    throw "Monorepo git root not found: $MonorepoRoot"
}

function Copy-ChangedSubtree {
    param(
        [string]$Subdir,
        [string]$TargetRoot
    )
    $raw = git -C $MonorepoRoot diff --name-status "$BaseCommit..HEAD" -- "$Subdir/"
    $count = 0
    foreach ($line in $raw) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $parts = $line -split "`t", 2
        if ($parts.Length -lt 2) { continue }
        $status = $parts[0].Trim()
        $rel = $parts[1].Trim().Substring($Subdir.Length + 1)
        $src = Join-Path $MonorepoRoot ($parts[1].Trim())
        $dst = Join-Path $TargetRoot $rel
        if ($status -eq "A" -or $status -eq "M") {
            $parent = Split-Path -Parent $dst
            if (-not (Test-Path $parent)) {
                New-Item -ItemType Directory -Path $parent -Force | Out-Null
            }
            Copy-Item -Path $src -Destination $dst -Force
            $count = $count + 1
        } elseif ($status -eq "D" -and (Test-Path $dst)) {
            Remove-Item -Path $dst -Force
            $count = $count + 1
        }
    }
    Write-Host "[SYNC] $Subdir -> $TargetRoot ($count files)" -ForegroundColor Green
}

Copy-ChangedSubtree -Subdir "os-main" -TargetRoot $LiveMainRoot
Copy-ChangedSubtree -Subdir "os-server" -TargetRoot $LiveServerRoot

if ($InstallSharedPkg) {
    $sharedPath = Join-Path $MonorepoRoot "packages\nnos-shared"
    $mainPy = Join-Path $LiveMainRoot ".venv\Scripts\python.exe"
    $srvPy = Join-Path $LiveServerRoot ".venv-hub\Scripts\python.exe"
    if (Test-Path $mainPy) {
        & $mainPy -m pip install -e $sharedPath --no-deps --quiet
    }
    if (Test-Path $srvPy) {
        & $srvPy -m pip install -e $sharedPath --no-deps --quiet
    }
    Write-Host "[SYNC] Installed nnos-shared editable package into local venvs." -ForegroundColor Cyan
}
