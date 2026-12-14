param(
    [string]$OsRoot = "D:\OS",
    [string]$OutputFile = "D:\OS\hub_seed_light.tar",
    [switch]$Serve,
    [int]$Port = 9090
)

$ErrorActionPreference = "Stop"
Set-Location $OsRoot

if (Test-Path $OutputFile) {
    Remove-Item $OutputFile -Force
}

Write-Host "[1/2] Packing lightweight Hub Server seed (excluding AI models & cold archives)..." -ForegroundColor Cyan
& tar `
    --exclude="models" `
    --exclude="model_cache" `
    --exclude="cold_archive" `
    --exclude="forensics" `
    --exclude="__pycache__" `
    --exclude="*.onnx" `
    --exclude="*.pt" `
    --exclude="*.pth" `
    --exclude="*.safetensors" `
    --exclude="*.bin" `
    --exclude="*.ckpt" `
    -cf $OutputFile data data_damine

$SizeMB = [math]::Round((Get-Item $OutputFile).Length / 1MB, 1)
Write-Host "[2/2] Created $OutputFile ($SizeMB MB)" -ForegroundColor Green

if ($Serve) {
    $PyExe = Join-Path $OsRoot "ninety-nine-os\.venv\Scripts\python.exe"
    if (-not (Test-Path $PyExe)) { $PyExe = "python" }
    Write-Host "Serving $OsRoot on port $Port (Ctrl+C to stop)..." -ForegroundColor Yellow
    & $PyExe -m http.server $Port
}
