$ErrorActionPreference = "Stop"
$raiz = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $raiz

Get-Process -Name "CapturaVoz" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 300

$python = Join-Path $raiz ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "No existe .venv. Crea el entorno con: python -m venv .venv && .venv\Scripts\pip install -r requirements.txt pyinstaller"
}

$modelo = Join-Path $raiz "models\vosk-model-small-es-0.42"
if (-not (Test-Path (Join-Path $modelo "conf"))) {
    Write-Host "Descargando modelo ligero de Vosk (~40 MB)..."
    & $python (Join-Path $raiz "tools\download_model.py")
}

$icono = Join-Path $raiz "packaging\icon.ico"
if (-not (Test-Path $icono)) {
    & $python (Join-Path $raiz "tools\make_icon.py")
}

$version = Join-Path $raiz "packaging\version_info.txt"
$entrada = Join-Path $raiz "run.py"
$dist = Join-Path $raiz "dist"
$work = Join-Path $raiz "build"

# Limpiar carpeta dist\models anterior: TODO va empaquetado dentro de un solo .exe.
$dist_models_old = Join-Path $dist "models"
if (Test-Path $dist_models_old) {
    Remove-Item -Recurse -Force $dist_models_old
}

# Empaquetado TODO-EN-UNO: ejecutable único autocontenido con modelo Vosk incrustado.
& $python -m PyInstaller `
    --noconfirm `
    --clean `
    --windowed `
    --onefile `
    --name "CapturaVoz" `
    --icon $icono `
    --version-file $version `
    --add-data "$modelo;models\vosk-model-small-es-0.42" `
    --collect-all vosk `
    --collect-all _sounddevice_data `
    --hidden-import pystray._win32 `
    --exclude-module PySide6 `
    --exclude-module PyQt5 `
    --exclude-module PyQt6 `
    --exclude-module tkinter `
    --exclude-module matplotlib `
    --exclude-module scipy `
    --exclude-module unittest `
    --exclude-module pydoc `
    --exclude-module doctest `
    --distpath $dist `
    --workpath $work `
    --specpath $work `
    $entrada

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller falló con código $LASTEXITCODE."
}

$exe = Join-Path $dist "CapturaVoz.exe"
if (-not (Test-Path $exe)) {
    throw "No se generó dist\CapturaVoz.exe"
}

$tamano = [math]::Round((Get-Item $exe).Length / 1MB, 1)
Write-Host ""
Write-Host "Listo (todo en un solo ejecutable): $exe ($tamano MB)" -ForegroundColor Green
