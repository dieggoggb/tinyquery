# tinyquery installer for Windows.
#
#   irm https://raw.githubusercontent.com/dieggoggb/tinyquery/main/setup.ps1 | iex
#
# Or from a clone:  .\setup.ps1
#
# Installs into %LOCALAPPDATA%\tinyquery:
#   app\             the source
#   bin\tinyquery.cmd  launcher (added to your user PATH)

$ErrorActionPreference = 'Stop'

$Repo       = if ($env:TINYQUERY_REPO)   { $env:TINYQUERY_REPO }   else { 'https://github.com/dieggoggb/tinyquery' }
$Branch     = if ($env:TINYQUERY_BRANCH) { $env:TINYQUERY_BRANCH } else { 'main' }
$InstallDir = Join-Path $env:LOCALAPPDATA 'tinyquery'
$AppDir     = Join-Path $InstallDir 'app'
$BinDir     = Join-Path $InstallDir 'bin'

function Say($msg)  { Write-Host "==> $msg" -ForegroundColor Cyan }
function Ok($msg)   { Write-Host "==> $msg" -ForegroundColor Green }
function Die($msg)  { Write-Host "error: $msg" -ForegroundColor Red; exit 1 }

# 1. Find Python 3.8+ ------------------------------------------------------------
$Python = $null
foreach ($candidate in @(@('py', '-3'), @('python'), @('python3'))) {
    $exe = $candidate[0]
    $pre = @($candidate | Select-Object -Skip 1)
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
    try {
        $path = & $exe @pre -c "import sys; print(sys.executable if sys.version_info >= (3, 8) else '')" 2>$null
        if ($LASTEXITCODE -eq 0 -and $path -and (Test-Path $path.Trim())) {
            $Python = $path.Trim()
            break
        }
    } catch { }
}
if (-not $Python) { Die 'Python 3.8 or newer is required (https://www.python.org/downloads/)' }
Say "using $(& $Python --version) at $Python"

# 2. Get the source: local checkout or download ------------------------------------
$Tmp = $null
if ($PSScriptRoot -and (Test-Path (Join-Path $PSScriptRoot 'tinyquery\engine.py'))) {
    $Src = $PSScriptRoot
    Say "installing from local checkout $Src"
} else {
    $Tmp = Join-Path ([IO.Path]::GetTempPath()) ("tinyquery-" + [guid]::NewGuid())
    New-Item -ItemType Directory -Path $Tmp | Out-Null
    $Url = "$Repo/archive/refs/heads/$Branch.zip"
    Say "downloading $Url"
    $Zip = Join-Path $Tmp 'src.zip'
    Invoke-WebRequest -Uri $Url -OutFile $Zip -UseBasicParsing
    Expand-Archive -Path $Zip -DestinationPath $Tmp
    $Src = (Get-ChildItem -Path $Tmp -Directory | Select-Object -First 1).FullName
    if (-not (Test-Path (Join-Path $Src 'tinyquery\engine.py'))) { Die 'downloaded archive does not look like tinyquery' }
}

try {
    # 3. Copy files and write the launcher --------------------------------------------
    if (Test-Path $AppDir) { Remove-Item -Recurse -Force $AppDir }
    New-Item -ItemType Directory -Force -Path $AppDir, $BinDir | Out-Null
    foreach ($item in @('tinyquery', 'tinyquery.py', 'LICENSE', 'examples')) {
        $from = Join-Path $Src $item
        if (Test-Path $from) { Copy-Item -Recurse -Force $from $AppDir }
    }
    Get-ChildItem -Path $AppDir -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force

    $Launcher = Join-Path $BinDir 'tinyquery.cmd'
    Set-Content -Path $Launcher -Encoding ASCII -Value @(
        '@echo off',
        "`"$Python`" `"$AppDir\tinyquery.py`" %*"
    )

    # 4. Add to the user PATH (current user only, no admin needed) -------------------
    $UserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (-not $UserPath) { $UserPath = '' }
    $entries = $UserPath -split ';' | Where-Object { $_ }
    if ($entries -notcontains $BinDir) {
        [Environment]::SetEnvironmentVariable('Path', (($entries + $BinDir) -join ';'), 'User')
        Say "added $BinDir to your user PATH (open a new terminal to pick it up)"
    }
    if (($env:Path -split ';') -notcontains $BinDir) { $env:Path = "$env:Path;$BinDir" }

    # 5. Verify ------------------------------------------------------------------------
    $version = & $Launcher --version
    if ($LASTEXITCODE -ne 0) { Die 'installed, but tinyquery failed to run' }
    Ok "installed $version to $Launcher"
    Write-Host ""
    Write-Host "try it:"
    Write-Host "    tinyquery `"SELECT dept, AVG(salary) FROM $AppDir\examples\employees.csv GROUP BY dept`""
} finally {
    if ($Tmp -and (Test-Path $Tmp)) { Remove-Item -Recurse -Force $Tmp }
}
