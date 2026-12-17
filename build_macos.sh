#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT_DIR"

PYTHON="${ROOT_DIR}/.venv/bin/python"
if [ ! -x "$PYTHON" ]; then
  echo "Creando entorno virtual .venv..."
  python3 -m venv .venv
  "$PYTHON" -m pip install --upgrade pip
  "$PYTHON" -m pip install -r requirements.txt pyinstaller
fi

MODEL_DIR="${ROOT_DIR}/models/vosk-model-small-es-0.42"
if [ ! -d "${MODEL_DIR}/conf" ]; then
  "$PYTHON" tools/download_model.py
fi

ICON_PNG="${ROOT_DIR}/packaging/icon.png"
ICON_ICNS="${ROOT_DIR}/packaging/icon.icns"
if [ ! -f "$ICON_PNG" ]; then
  "$PYTHON" tools/make_icon.py
fi

# Generar .icns nativo con sips + iconutil (incluidos en macOS).
if [ ! -f "$ICON_ICNS" ] && command -v iconutil >/dev/null 2>&1; then
  ICONSET="${ROOT_DIR}/build/CapturaVoz.iconset"
  rm -rf "$ICONSET"
  mkdir -p "$ICONSET"
  for sz in 16 32 64 128 256 512; do
    sips -z "$sz" "$sz" "$ICON_PNG" --out "${ICONSET}/icon_${sz}x${sz}.png" >/dev/null
    sz2=$((sz * 2))
    sips -z "$sz2" "$sz2" "$ICON_PNG" --out "${ICONSET}/icon_${sz}x${sz}@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET" -o "$ICON_ICNS"
fi

ICON_ARG=()
if [ -f "$ICON_ICNS" ]; then
  ICON_ARG=(--icon "$ICON_ICNS")
fi

# Empaquetado TODO-EN-UNO: todo (Python, Vosk, modelo español y AppKit) va dentro de CapturaVoz.app.
"$PYTHON" -m PyInstaller \
  --noconfirm \
  --clean \
  --windowed \
  --onedir \
  --name "CapturaVoz" \
  --osx-bundle-identifier "com.capturavoz.app" \
  "${ICON_ARG[@]}" \
  --add-data "${MODEL_DIR}:models/vosk-model-small-es-0.42" \
  --collect-all vosk \
  --collect-all _sounddevice_data \
  --hidden-import pystray._darwin \
  --hidden-import AppKit \
  --hidden-import Foundation \
  --hidden-import PyObjCTools.AppHelper \
  --exclude-module PySide6 \
  --exclude-module PyQt5 \
  --exclude-module PyQt6 \
  --exclude-module tkinter \
  --exclude-module unittest \
  --exclude-module pydoc \
  --exclude-module doctest \
  --distpath "${ROOT_DIR}/dist" \
  --workpath "${ROOT_DIR}/build" \
  --specpath "${ROOT_DIR}/build" \
  run.py

APP_BUNDLE="${ROOT_DIR}/dist/CapturaVoz.app"
PLIST="${APP_BUNDLE}/Contents/Info.plist"
if [ -f "$PLIST" ]; then
  /usr/libexec/PlistBuddy -c "Delete :LSUIElement" "$PLIST" 2>/dev/null || true
  /usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" "$PLIST"

  /usr/libexec/PlistBuddy -c "Delete :NSMicrophoneUsageDescription" "$PLIST" 2>/dev/null || true
  /usr/libexec/PlistBuddy -c "Add :NSMicrophoneUsageDescription string 'CapturaVoz necesita acceso al micrófono para escuchar la palabra captura en segundo plano (100 % local, sin internet).'" "$PLIST"

  /usr/libexec/PlistBuddy -c "Delete :NSScreenCaptureUsageDescription" "$PLIST" 2>/dev/null || true
  /usr/libexec/PlistBuddy -c "Add :NSScreenCaptureUsageDescription string 'CapturaVoz necesita permiso de grabación de pantalla para tomar capturas instantáneas cuando digas captura.'" "$PLIST"
fi

# Firma ad-hoc requerida en macOS Apple Silicon (M1/M2/M3/M4).
if command -v codesign >/dev/null 2>&1; then
  codesign --force --deep --sign - "$APP_BUNDLE"
fi

ARCH="$(uname -m)"
ZIP_OUT="${ROOT_DIR}/dist/CapturaVoz-macOS-${ARCH}.zip"
rm -f "$ZIP_OUT"
ditto -c -k --sequesterRsrc --keepParent "$APP_BUNDLE" "$ZIP_OUT"

echo ""
echo "Listo (app todo-en-uno): ${APP_BUNDLE}"
echo "Archivo portable listo para compartir: ${ZIP_OUT}"
echo "Al abrirla por primera vez, concede permisos de Micrófono y Grabación de pantalla en Ajustes del Sistema."
