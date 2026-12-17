from __future__ import annotations

import ctypes
import io
import logging
import os
import platform
import queue
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from PIL import Image

from .config import Settings, is_macos, is_windows

try:
    import mss
except Exception:  # pragma: no cover
    mss = None

LOG = logging.getLogger(__name__)
_DPI_INITIALIZED = False


@dataclass(frozen=True)
class CaptureResult:
    ok: bool
    path: Path | None
    capture_ms: float
    error: str = ""


def init_dpi_awareness() -> None:
    """Activa DPI Per-Monitor V2 en Windows para capturas nítidas en pantallas 4K/escaladas."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or not is_windows():
        return
    _DPI_INITIALIZED = True
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.WinDLL("user32").SetProcessDPIAware()
    except Exception:
        pass


def _macos_major_version() -> int:
    if not is_macos():
        return 0
    try:
        ver = platform.mac_ver()[0]
        return int(ver.split(".")[0]) if ver else 0
    except Exception:
        return 0


def _open_mss():
    factory = getattr(mss, "MSS", None) or mss.mss
    return factory()


def _macos_display_count() -> int:
    try:
        from AppKit import NSScreen  # type: ignore

        screens = NSScreen.screens()
        return max(1, len(screens))
    except Exception:
        pass
    if mss is not None:
        try:
            with _open_mss() as sct:
                return max(1, len(sct.monitors) - 1)
        except Exception:
            pass
    return 1


def _copy_image_windows(img: Image.Image) -> None:
    """Copia una imagen Pillow al portapapeles de Windows (CF_DIB) usando solo ctypes."""
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "BMP")
    dib_bytes = buf.getvalue()[14:]  # Quitar cabecera BITMAPFILEHEADER de 14 bytes
    buf.close()

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_bool
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool

    gmem_moveable = 0x0002
    cf_dib = 8

    hglobal = kernel32.GlobalAlloc(gmem_moveable, len(dib_bytes))
    if not hglobal:
        return
    ptr = kernel32.GlobalLock(hglobal)
    if not ptr:
        kernel32.GlobalFree(hglobal)
        return
    try:
        ctypes.memmove(ptr, dib_bytes, len(dib_bytes))
    finally:
        kernel32.GlobalUnlock(hglobal)

    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)

    if not opened:
        kernel32.GlobalFree(hglobal)
        return

    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(cf_dib, hglobal):
            kernel32.GlobalFree(hglobal)
    finally:
        user32.CloseClipboard()


def _copy_png_macos(png_path: Path) -> None:
    """Copia un PNG ya guardado al portapapeles de macOS con osascript nativo."""
    escaped = str(png_path).replace("\\", "\\\\").replace('"', '\\"')
    script = f'set the clipboard to (read (POSIX file "{escaped}") as «class PNGf»)'
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
        )
    except Exception:
        LOG.debug("No se pudo copiar la captura al portapapeles en macOS", exc_info=True)


def abrir_carpeta_capturas(carpeta: Path) -> None:
    """Abre la carpeta de capturas en el Explorador (Windows) o Finder (macOS)."""
    carpeta.mkdir(parents=True, exist_ok=True)
    try:
        if is_windows():
            os.startfile(str(carpeta))  # type: ignore[attr-defined]
        elif is_macos():
            subprocess.Popen(
                ["/usr/bin/open", str(carpeta)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            subprocess.Popen(
                ["xdg-open", str(carpeta)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except Exception:
        LOG.exception("No se pudo abrir la carpeta %s", carpeta)


@dataclass
class _SaveJob:
    raw_bgra: bytes | None
    size: tuple[int, int]
    dest_path: Path
    compress_level: int
    copy_clipboard: bool
    on_saved: Callable[[CaptureResult], None] | None
    capture_ms: float


class ScreenCapturer:
    """Capturador de pantalla de latencia ultrabaja para Windows y macOS.

    - En Windows captura el buffer de píxeles en ~15-35 ms con `mss` y guarda el PNG
      + portapapeles en un hilo secundario para no bloquear nunca la detección de voz.
    - En macOS usa `mss` en versiones compatibles y `/usr/sbin/screencapture -x` nativo
      (ScreenCaptureKit) en macOS 15+ Sequoia o como respaldo automático.
    """

    def __init__(self) -> None:
        init_dpi_awareness()
        self._queue: queue.Queue[_SaveJob | None] = queue.Queue(maxsize=16)
        self._worker = threading.Thread(
            target=self._save_loop,
            name="CapturaVozSaver",
            daemon=True,
        )
        self._worker.start()

    def close(self, wait: bool = True) -> None:
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if wait and self._worker.is_alive():
            self._worker.join(timeout=3.0)

    def _build_dest_path(self, settings: Settings) -> Path:
        carpeta = settings.ruta_capturas()
        carpeta.mkdir(parents=True, exist_ok=True)
        ahora = datetime.now()
        ms = ahora.microsecond // 1000
        nombre = f"Captura_{ahora.strftime('%Y-%m-%d_%H-%M-%S')}_{ms:03d}.png"
        ruta = carpeta / nombre
        idx = 1
        while ruta.exists():
            ruta = carpeta / f"Captura_{ahora.strftime('%Y-%m-%d_%H-%M-%S')}_{ms:03d}_{idx}.png"
            idx += 1
        return ruta

    def _grab_mss(self, pantalla: str) -> tuple[bytes, tuple[int, int]] | None:
        if mss is None:
            return None
        with _open_mss() as sct:
            if not sct.monitors:
                return None
            if pantalla == "principal" and len(sct.monitors) > 1:
                monitor = sct.monitors[1]
            else:
                monitor = sct.monitors[0]
            shot = sct.grab(monitor)
            raw = bytes(shot.bgra)
            size = (shot.width, shot.height)
            if size[0] <= 0 or size[1] <= 0 or not raw:
                return None
            # En macOS sin permiso de Grabación de Pantalla, mss puede devolver un buffer todo en ceros.
            if is_macos() and not any(raw[::4096]):
                return None
            return raw, size

    def _grab_macos_native(self, pantalla: str, dest_path: Path) -> Path:
        """Usa `/usr/sbin/screencapture -x` (nativo Apple, compatible con macOS 15+ Sequoia)."""
        if pantalla == "principal":
            cmd = ["/usr/sbin/screencapture", "-x", "-m", "-t", "png", str(dest_path)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0)
            if res.returncode != 0 or not dest_path.exists():
                raise RuntimeError(
                    "macOS bloqueó la captura. Activa «Grabación de pantalla» en "
                    "Ajustes del Sistema → Privacidad y seguridad."
                )
            return dest_path

        n_displays = _macos_display_count()
        if n_displays <= 1:
            cmd = ["/usr/sbin/screencapture", "-x", "-t", "png", str(dest_path)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0)
            if res.returncode != 0 or not dest_path.exists():
                raise RuntimeError(
                    "macOS bloqueó la captura. Activa «Grabación de pantalla» en "
                    "Ajustes del Sistema → Privacidad y seguridad."
                )
            return dest_path

        # Múltiples monitores en macOS: screencapture captura todos en una sola llamada.
        tmp_dir = Path(tempfile.mkdtemp(prefix="captura_voz_"))
        try:
            parts = [tmp_dir / f"d{i}.png" for i in range(n_displays)]
            cmd = ["/usr/sbin/screencapture", "-x", "-t", "png", *[str(p) for p in parts]]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0)
            existing = [p for p in parts if p.exists() and p.stat().st_size > 0]
            if res.returncode != 0 or not existing:
                raise RuntimeError(
                    "macOS bloqueó la captura multipantalla. Revisa permiso de Grabación de pantalla."
                )
            if len(existing) == 1:
                existing[0].replace(dest_path)
                return dest_path

            imgs = [Image.open(p) for p in existing]
            try:
                total_w = sum(im.width for im in imgs)
                max_h = max(im.height for im in imgs)
                canvas = Image.new("RGB", (total_w, max_h), (0, 0, 0))
                x_off = 0
                for im in imgs:
                    canvas.paste(im.convert("RGB"), (x_off, 0))
                    x_off += im.width
                canvas.save(dest_path, "PNG", compress_level=1)
            finally:
                for im in imgs:
                    im.close()
            return dest_path
        finally:
            for item in tmp_dir.glob("*"):
                try:
                    item.unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                tmp_dir.rmdir()
            except OSError:
                pass

    def capturar(
        self,
        settings: Settings,
        on_saved: Callable[[CaptureResult], None] | None = None,
        sync: bool = False,
    ) -> CaptureResult:
        """Toma la captura inmediatamente y encola el guardado PNG/portapapeles sin bloquear."""
        t0 = time.perf_counter()
        try:
            dest_path = self._build_dest_path(settings)
            prefer_macos_native = is_macos() and _macos_major_version() >= 15

            raw_pair: tuple[bytes, tuple[int, int]] | None = None
            if not prefer_macos_native:
                try:
                    raw_pair = self._grab_mss(settings.pantalla)
                except Exception:
                    if not is_macos():
                        raise
                    LOG.debug("mss falló en macOS; usando screencapture nativo", exc_info=True)

            if raw_pair is not None:
                raw_bgra, size = raw_pair
                capture_ms = (time.perf_counter() - t0) * 1000.0
                job = _SaveJob(
                    raw_bgra=raw_bgra,
                    size=size,
                    dest_path=dest_path,
                    compress_level=settings.compresion_png,
                    copy_clipboard=settings.copiar_al_portapapeles,
                    on_saved=on_saved,
                    capture_ms=capture_ms,
                )
                if sync:
                    return self._execute_save_job(job)
                try:
                    self._queue.put_nowait(job)
                except queue.Full:
                    return self._execute_save_job(job)
                return CaptureResult(ok=True, path=dest_path, capture_ms=capture_ms)

            if is_macos():
                self._grab_macos_native(settings.pantalla, dest_path)
                capture_ms = (time.perf_counter() - t0) * 1000.0
                job = _SaveJob(
                    raw_bgra=None,
                    size=(0, 0),
                    dest_path=dest_path,
                    compress_level=settings.compresion_png,
                    copy_clipboard=settings.copiar_al_portapapeles,
                    on_saved=on_saved,
                    capture_ms=capture_ms,
                )
                if sync:
                    return self._execute_save_job(job)
                self._queue.put_nowait(job)
                return CaptureResult(ok=True, path=dest_path, capture_ms=capture_ms)

            raise RuntimeError("No hay backend de captura disponible (instala mss).")
        except Exception as exc:
            capture_ms = (time.perf_counter() - t0) * 1000.0
            LOG.exception("Error tomando captura de pantalla")
            res = CaptureResult(ok=False, path=None, capture_ms=capture_ms, error=str(exc))
            if on_saved:
                on_saved(res)
            return res

    def _execute_save_job(self, job: _SaveJob) -> CaptureResult:
        t_save = time.perf_counter()
        try:
            if job.raw_bgra is not None:
                img = Image.frombytes("RGB", job.size, job.raw_bgra, "raw", "BGRX")
                img.save(job.dest_path, "PNG", compress_level=job.compress_level)
                if job.copy_clipboard:
                    if is_windows():
                        _copy_image_windows(img)
                    elif is_macos():
                        _copy_png_macos(job.dest_path)
            elif job.copy_clipboard and is_macos() and job.dest_path.exists():
                _copy_png_macos(job.dest_path)

            save_ms = (time.perf_counter() - t_save) * 1000.0
            LOG.info(
                "Captura guardada en %s (captura=%.0f ms, disco/portapapeles=%.0f ms)",
                job.dest_path,
                job.capture_ms,
                save_ms,
            )
            result = CaptureResult(ok=True, path=job.dest_path, capture_ms=job.capture_ms)
        except Exception as exc:
            LOG.exception("Error guardando captura en %s", job.dest_path)
            result = CaptureResult(
                ok=False,
                path=None,
                capture_ms=job.capture_ms,
                error=str(exc),
            )

        if job.on_saved:
            try:
                job.on_saved(result)
            except Exception:
                LOG.debug("Error en callback on_saved", exc_info=True)
        return result

    def _save_loop(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                break
            self._execute_save_job(job)
