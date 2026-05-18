# Build the prospector-rate-bridge one-file Windows .exe.
#
# Usage (from this directory):
#     ./build.ps1
#
# Output: dist/prospector-rate-bridge.exe

$ErrorActionPreference = "Stop"

Set-Location -Path $PSScriptRoot

python -m pip install -r requirements-build.txt

if (Test-Path build) { Remove-Item -Recurse -Force build }
if (Test-Path dist)  { Remove-Item -Recurse -Force dist  }

pyinstaller --clean -y prospector-rate-bridge.spec

$exe = Join-Path $PSScriptRoot "dist\prospector-rate-bridge.exe"
if (Test-Path $exe) {
    $size = (Get-Item $exe).Length / 1MB
    Write-Host ""
    Write-Host ("Built {0} ({1:N1} MB)" -f $exe, $size) -ForegroundColor Green
} else {
    Write-Host "Build finished but no .exe was produced." -ForegroundColor Red
    exit 1
}
