param([string]$PythonPath = "")

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $ProjectDir
$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"
$BuildVenv = Join-Path $ProjectDir ".build-venv"
$BuildLock = Join-Path $ProjectDir "requirements-build.lock"
if (-not $env:PYINSTALLER_CONFIG_DIR) {
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $ProjectDir ".pyinstaller-cache"
}

function Test-CompatiblePython {
    param([string]$Command, [string[]]$Arguments = @())
    try {
        & $Command @Arguments -c "import sys; raise SystemExit(0 if (3, 10) <= sys.version_info[:2] < (3, 14) else 1)" 2>$null | Out-Null
        return $LASTEXITCODE -eq 0
    }
    catch {
        return $false
    }
}

function Invoke-NativeChecked {
    param([string]$Command, [string[]]$Arguments = @())
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Comando non riuscito ($LASTEXITCODE): $Command $($Arguments -join ' ')"
    }
}

function Find-InnoSetupCompiler {
    $Command = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
    if ($Command) {
        return $Command.Source
    }

    $Candidates = @(
        (Join-Path $env:ProgramFiles "Inno Setup 7\ISCC.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 7\ISCC.exe"),
        (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
    )
    foreach ($Candidate in $Candidates) {
        if ($Candidate -and (Test-Path $Candidate)) {
            return $Candidate
        }
    }

    throw @"
Inno Setup non è installato. Serve per creare OMISSIS-Setup.exe.

Installa la versione verificata con:
  .\scripts\install_inno_setup.ps1

Poi rilancia:
  .\scripts\build_windows_app.ps1
"@
}

$PythonCommand = $null
$PythonArgs = @()

if ($PythonPath) {
    if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf) -or
        -not (Test-CompatiblePython -Command $PythonPath)) {
        throw "L'interprete Python specificato non è valido o non è compatibile: $PythonPath"
    }
    $PythonCommand = $PythonPath
}
elseif (Get-Command py -ErrorAction SilentlyContinue) {
    foreach ($minor in @("12", "13", "11", "10")) {
        if (Test-CompatiblePython -Command "py" -Arguments @("-3.$minor")) {
            $PythonCommand = "py"
            $PythonArgs = @("-3.$minor")
            break
        }
    }
}

if (-not $PythonCommand) {
    foreach ($candidate in @("python3.12", "python3.13", "python3.11", "python3.10", "python")) {
        if ((Get-Command $candidate -ErrorAction SilentlyContinue) -and (Test-CompatiblePython -Command $candidate)) {
            $PythonCommand = $candidate
            break
        }
    }
}

if (-not $PythonCommand) {
    Write-Host "Serve Python 3.10, 3.11, 3.12 o 3.13 per la build, ma non e stato trovato nessun interprete compatibile."
    Write-Host "Installa Python 3.12 da una fonte verificata e rilancia:"
    Write-Host "  .\scripts\build_windows_app.ps1"
    Write-Host ""
    Write-Host "Lo script non scarica interpreti o dipendenze non fissate: usa esclusivamente requirements-build.lock e verifica gli hash."
    exit 1
}

if (-not (Test-Path $BuildLock -PathType Leaf)) {
    throw "Lock di build mancante: $BuildLock"
}

if (Test-Path $BuildVenv) {
    Remove-Item -Recurse -Force $BuildVenv
}
if ($PythonArgs.Count -gt 0) {
    Invoke-NativeChecked -Command $PythonCommand -Arguments ($PythonArgs + @("-m", "venv", $BuildVenv))
}
else {
    Invoke-NativeChecked -Command $PythonCommand -Arguments @("-m", "venv", $BuildVenv)
}

$BuildPython = Join-Path $BuildVenv "Scripts\python.exe"
$BuildPyInstaller = Join-Path $BuildVenv "Scripts\pyinstaller.exe"
Invoke-NativeChecked -Command $BuildPython -Arguments @(
    "-m", "pip", "install", "--require-hashes", "--only-binary=:all:", "-r", $BuildLock
)
Invoke-NativeChecked -Command $BuildPython -Arguments @(
    "-m", "pip", "install", "--no-index", "--no-deps", "--no-build-isolation", "-e", "."
)
Invoke-NativeChecked -Command $BuildPython -Arguments @("-m", "pip", "check")

$AppVersion = (& $BuildPython -c "from privacy_guardian import __version__; print(__version__)").Trim()
if ($AppVersion -notmatch '^\d+\.\d+\.\d+([.-][0-9A-Za-z.-]+)?$') {
    throw "Versione OMISSIS non valida: $AppVersion"
}
$InnoCompiler = Find-InnoSetupCompiler

if (Test-Path "build") {
    Remove-Item -Recurse -Force "build"
}
if (Test-Path "dist") {
    Remove-Item -Recurse -Force "dist"
}

Invoke-NativeChecked -Command $BuildPython -Arguments @(
    "scripts\create_app_icon.py"
)

& $BuildPyInstaller `
    --name "OMISSIS" `
    --windowed `
    --clean `
    --icon assets\app_icon.ico `
    --collect-data privacy_guardian `
    --collect-all docx `
    --collect-all pypdf `
    --collect-all pypdfium2 `
    --collect-all reportlab `
    --collect-all cryptography `
    --collect-all spacy `
    --collect-all it_core_news_sm `
    src\privacy_guardian\app.py
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller non è riuscito a creare la build Windows ($LASTEXITCODE)."
}

Compress-Archive `
    -Path "dist\OMISSIS" `
    -DestinationPath "dist\OMISSIS-Windows.zip" `
    -Force

Invoke-NativeChecked -Command $InnoCompiler -Arguments @(
    "/DAppVersion=$AppVersion",
    "scripts\omissis_installer.iss"
)

if (-not (Test-Path "dist\OMISSIS-Setup.exe")) {
    throw "Inno Setup non ha prodotto dist\OMISSIS-Setup.exe."
}

Write-Host "Build completata: $ProjectDir\dist\OMISSIS-Setup.exe"
Write-Host "Versione portatile: $ProjectDir\dist\OMISSIS-Windows.zip"
