[CmdletBinding()]
param(
    [switch]$Install,
    [switch]$NoLaunch,
    [string]$DataDir = ''
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($env:OS -ne 'Windows_NT') { throw 'Build this package on Windows 10/11 x64.' }

$RepoRoot = Split-Path -Parent $PSScriptRoot
$BuildVenv = Join-Path $RepoRoot '.desktop-build-venv'
$Python = Join-Path $BuildVenv 'Scripts/python.exe'
Push-Location $RepoRoot
try {
    if (-not (Test-Path -LiteralPath $Python)) {
        if (Get-Command py -ErrorAction SilentlyContinue) {
            & py -3 -m venv $BuildVenv
        } else {
            & python -m venv $BuildVenv
        }
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the build virtual environment.' }
    }
    & $Python -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11+ is required"; assert sys.maxsize > 2**32, "64-bit Python is required"'
    if ($LASTEXITCODE -ne 0) { throw 'Use 64-bit Python 3.11+ (3.12 recommended).' }
    & $Python -m pip install '.[desktop,dev]' 'pyinstaller>=6.16,<7'
    if ($LASTEXITCODE -ne 0) { throw 'Desktop dependency installation failed.' }

    Push-Location (Join-Path $RepoRoot 'frontend')
    try {
        & npm.cmd ci
        if ($LASTEXITCODE -ne 0) { throw 'npm ci failed. Install Node.js 22.12+.' }
        & npm.cmd run build
        if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed.' }
    } finally { Pop-Location }

    New-Item -ItemType Directory -Path (Join-Path $RepoRoot 'work') -Force | Out-Null
    & $Python -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw 'Tests failed; package was not built.' }
    & $Python -m ruff check src tests scripts packaging/windows
    if ($LASTEXITCODE -ne 0) { throw 'Lint failed; package was not built.' }
    & $Python packaging/windows/make_icon.py
    if ($LASTEXITCODE -ne 0) { throw 'Icon generation failed.' }
    & $Python -m PyInstaller --noconfirm --clean packaging/windows/MemoryHub.spec
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed.' }

    $Package = Join-Path $RepoRoot 'dist/MemoryHub'
    $Report = Join-Path $RepoRoot 'dist/desktop-self-test.json'
    $CheckArgs = '--self-test --report "{0}"' -f $Report
    $Check = Start-Process -FilePath (Join-Path $Package 'MemoryHub.exe') -ArgumentList $CheckArgs -WindowStyle Hidden -PassThru
    if (-not $Check.WaitForExit(60000)) {
        $Check.Kill()
        throw 'Packaged service self-test timed out.'
    }
    if ($Check.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $Report)) {
        throw "Packaged service self-test failed. See $Report"
    }
    $Result = Get-Content -LiteralPath $Report -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $Result.passed) { throw "Packaged service self-test failed. See $Report" }
    $HookExe = Join-Path $Package 'memory-hub-hook.exe'
    $HookSmokeDir = Join-Path $RepoRoot 'work/hook-smoke'
    $HookStatus = & $HookExe --status --data-dir $HookSmokeDir
    if ($LASTEXITCODE -ne 0 -or ($HookStatus -notmatch '"offline"')) {
        throw "Packaged hook helper self-test failed: $HookStatus"
    }
    '{}' | & $HookExe --data-dir $HookSmokeDir --tool codex
    if ($LASTEXITCODE -ne 0) { throw 'Packaged hook helper stdin smoke test failed.' }
    Copy-Item -LiteralPath (Join-Path $RepoRoot 'scripts/install_windows.ps1') -Destination (Join-Path $RepoRoot 'dist/install_windows.ps1')
    Copy-Item -LiteralPath (Join-Path $RepoRoot 'packaging/windows/Install.cmd') -Destination (Join-Path $RepoRoot 'dist/Install.cmd')
    Copy-Item -LiteralPath (Join-Path $RepoRoot 'docs/guide/windows-desktop.md') -Destination (Join-Path $RepoRoot 'dist/README.md')
    Write-Host "Built and self-tested: $Package"
    if ($Install) {
        & (Join-Path $RepoRoot 'scripts/install_windows.ps1') -PackagePath $Package -DataDir $DataDir -NoLaunch:$NoLaunch
    }
} finally { Pop-Location }
