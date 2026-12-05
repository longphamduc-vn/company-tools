<#
Build a single file dist\KingCleaner.exe for machines without Python.

  powershell -ExecutionPolicy Bypass -File build.ps1

Uses an isolated venv (.build_venv) so only Excel KING Cleaner's own dependencies are bundled.
--onefile: one exe to hand out, nothing else to copy alongside it.
#>
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$venv = Join-Path $PSScriptRoot '.build_venv'
$py = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path $py)) {
    Write-Host 'Creating build venv...'
    python -m venv $venv
}
& $py -m pip install --quiet --upgrade pip
& $py -m pip install --quiet 'pywin32>=306' 'pyinstaller>=6.0'

if (-not (Test-Path 'kingcleaner\kingcleaner.ico')) { python tools\make_icon.py }

# drop output of the old --onedir build so only the exe is left in dist
foreach ($old in 'dist\KingCleaner', 'dist\KingCleaner-*.zip') {
    if (Test-Path $old) { Remove-Item $old -Recurse -Force }
}

# absolute paths: with --specpath PyInstaller resolves relative ones from the spec folder
$ico = Join-Path $PSScriptRoot 'kingcleaner\kingcleaner.ico'
& $py -m PyInstaller --noconfirm --clean `
    --onefile --windowed `
    --name KingCleaner `
    --icon $ico `
    --version-file (Join-Path $PSScriptRoot 'tools\version_info.txt') `
    --add-data "$ico;." `
    --hidden-import win32timezone `
    --distpath (Join-Path $PSScriptRoot 'dist') `
    --workpath (Join-Path $PSScriptRoot 'build') `
    --specpath (Join-Path $PSScriptRoot 'build') `
    (Join-Path $PSScriptRoot 'run_kingcleaner.py')
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)" }

Write-Host "Built: dist\KingCleaner.exe"
