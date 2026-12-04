<#
Build dist\KingCleaner\KingCleaner.exe (+ dist\KingCleaner-<version>.zip) for machines without Python.

  powershell -ExecutionPolicy Bypass -File build.ps1

Uses an isolated venv (.build_venv) so only Excel KING Cleaner's own dependencies are bundled.
--onedir (not --onefile): starts faster and is flagged far less by antivirus.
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

$version = (Select-String -Path 'kingcleaner\__init__.py' -Pattern '__version__ = "(.+)"').Matches[0].Groups[1].Value

# absolute paths: with --specpath PyInstaller resolves relative ones from the spec folder
$ico = Join-Path $PSScriptRoot 'kingcleaner\kingcleaner.ico'
& $py -m PyInstaller --noconfirm --clean `
    --onedir --windowed `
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

$zip = "dist\KingCleaner-$version.zip"
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path 'dist\KingCleaner' -DestinationPath $zip
Write-Host "Built: dist\KingCleaner\KingCleaner.exe"
Write-Host "Zip  : $zip"
