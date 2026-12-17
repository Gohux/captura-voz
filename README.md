# CapturaVoz · Capturas de pantalla instantáneas por voz (Windows y macOS)

Fork ultraligero de `comandos_voz_hugo` diseñado con un **único objetivo**: vivir silenciosamente en segundo plano sin palabra de activación y tomar una captura de pantalla en **menos de 1 segundo (~0.25–0.45 s)** en cuanto digas **«captura»**.

Todo ocurre **100 % local y sin internet** usando un motor optimizado de *keyword spotting* con Vosk (sin PySide6, sin Whisper, sin pywin32).

## Por qué es mucho más ligero y rápido que el proyecto original

| Aspecto | Original (`Computadora` v3) | Fork (`CapturaVoz` v1) |
|---|---|---|
| Interfaz / peso | PySide6 + orbe 60 FPS + Whisper (~380+ MB en disco, ~650+ MB RAM) | **Un solo ejecutable autocontenido** (`81.3 MB` `.exe` todo-en-uno con modelo incluido, `~175 MB` RAM) |
| Palabra de activación | Requería decir «Computadora» y esperar silencio | **Ninguna**: dices **«captura»** y dispara al instante |
| Latencia de captura | ~1.5 – 3.0 s | **~0.25 s detección + ~0.03 s captura** (~0.28 s total en Windows; ~0.43 s en macOS) |
| Uso de CPU en reposo | Decodificación continua de vocabulario completo (~6.8 % núcleo) | Gramática restringida (552 palabras con distractores) + VAD con *pre-roll* (**~0.6 % / ~0 % en reposo, ~1.7 % hablando**) |
| Compatibilidad | Solo Windows | **Windows 10/11** y **macOS (Apple Silicon e Intel)** |

## Cómo logra precisión con distintos acentos, tonos y entornos

1. **Gramática de *keyword spotting* con 552 palabras (objetivos + distractores fonéticos)**: incluye las variantes de «captura» junto a palabras parecidas (*factura, cultura, fractura, cobertura, arquitectura, cápsula, capítulo, basura, pintura…*) y conversación común + `[unk]`. Así reconoce acentos que suavizan la «p» (*«catura»*), voces muy graves o agudas, rápidas o lentas, y rechaza falsos positivos durante llamadas o charlas.
2. **Preprocesamiento continuo (bloques de 40 ms)**:
   - Filtro paso alto continuo sin clics (~44 Hz) que conserva voces graves.
   - Control automático de ganancia (**AGC**) adaptativo que eleva susurros y micrófonos lejanos hasta 8× y limita suavemente (`tanh`) voces fuertes para no distorsionar consonantes.
   - **Pre-roll de 360 ms** antes de despertar el decodificador para no cortar jamás la sílaba inicial *«cap-»*.
3. **Captura instantánea + efecto visual de costo cero**:
   - **Windows**: `mss` (DPI-aware Per-Monitor V2) captura píxeles en ~20–36 ms y guarda PNG rápido (`compress_level=1`) + copia al portapapeles (`CF_DIB` puro en `ctypes`) en un hilo secundario.
   - **macOS**: usa `mss` en versiones compatibles y `/usr/sbin/screencapture -x` nativo (ScreenCaptureKit) en macOS 15+ Sequoia, con portapapeles nativo vía `osascript` y soporte multipantalla.
   - **Efecto visual no invasivo** (`captura_voz/visual.py`): borde luminoso cian de 5 px alrededor de la pantalla durante `220 ms` (click-through, no roba foco, se ejecuta **después** de capturar con ~0.37 ms de disparo y **0 % CPU / 0 KB RAM** en reposo).

---

## Instalación y uso rápido

### Windows

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python tools\download_model.py
.\.venv\Scripts\python run.py
```

Para generar el ejecutable único todo-en-uno (`dist\CapturaVoz.exe`, con el modelo incrustado adentro):

```powershell
.\.venv\Scripts\pip install pyinstaller
powershell -ExecutionPolicy Bypass -File build_windows.ps1
```

> `dist\CapturaVoz.exe` es **100 % autocontenido**: puedes mover ese único archivo a cualquier PC con Windows 10/11 sin carpetas adicionales.

### macOS (Apple Silicon M1/M2/M3/M4 e Intel)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python tools/download_model.py
python run.py
```

Para generar la app nativa todo-en-uno (`dist/CapturaVoz.app` y `dist/CapturaVoz-macOS-*.zip`, sin icono en el Dock y con el modelo incrustado adentro):

```bash
chmod +x build_macos.sh
./build_macos.sh
open dist/CapturaVoz.app
```

> **Compilación en la nube (sin Mac físico)**: el proyecto incluye [.github/workflows/build-releases.yml](.github/workflows/build-releases.yml) para compilar automáticamente tanto Windows (`CapturaVoz.exe`) como macOS Apple Silicon (`arm64`) e Intel (`x86_64`) desde GitHub Actions.
>
> **Permisos en macOS**: la primera vez, acepta los avisos de **Micrófono** y **Grabación de pantalla** en *Ajustes del Sistema → Privacidad y seguridad*.

---

## Opciones y configuración

Haz clic en el icono de cámara en la bandeja del sistema (Windows) o barra de menú (macOS):

- **Tomar captura ahora**: dispara una captura manual al instante.
- **Pausar / Reanudar escucha**: detiene el procesamiento sin cerrar la app.
- **Abrir carpeta de capturas**: abre `Pictures/Capturas` (personalizable en `config.json`).
- **Pantalla**: *Todas las pantallas* o *Solo pantalla principal*.
- **Sensibilidad de voz**:
  - **Alta**: máxima tolerancia a acentos fuertes, susurros o ruido (confirma en 40 ms).
  - **Normal** *(recomendada)*: equilibrio ideal entre velocidad (~240 ms) y cero falsos positivos.
  - **Estricta**: ideal si hablas mucho en videollamadas y quieres filtro extra.
- **Micrófono**: cambio en caliente sin reiniciar.
- **Copiar captura al portapapeles**: lista para pegar (`Ctrl+V` / `Cmd+V`).
- **Sonido al capturar**: clic de obturador sutil y no bloqueante.
- **Efecto visual al capturar**: pulso luminoso no invasivo de 220 ms en los bordes de la pantalla (0 % consumo en reposo).
- **Iniciar con Windows / macOS**: Registro `HKCU\Run` en Windows o `LaunchAgent` en macOS.

### Flags de línea de comandos

```bash
python run.py --headless           # Segundo plano puro sin icono de bandeja
python run.py --probar-captura     # Toma una captura inmediata y muestra latencia en ms
python run.py --listar-microfonos  # Lista los micrófonos detectados
python run.py --verbose            # Muestra logs detallados en consola
```
