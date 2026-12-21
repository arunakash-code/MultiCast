# One-time setup for MultiCast on Windows: installs the Python packages and FFmpeg (via winget).
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
Write-Host "Installing Python packages..." -ForegroundColor Cyan
python -m pip install --upgrade -r requirements.txt
$ff = Get-Command ffmpeg -ErrorAction SilentlyContinue
if (-not $ff -and -not (Test-Path "$env:LOCALAPPDATA\Microsoft\WinGet\Links\ffmpeg.exe")) {
    Write-Host "Installing FFmpeg (Gyan full build) with winget..." -ForegroundColor Cyan
    winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
}
Write-Host "Checking this PC..." -ForegroundColor Cyan
python multicast.py --selftest
Write-Host "`nDone. Start the app with MultiCast.bat." -ForegroundColor Green
