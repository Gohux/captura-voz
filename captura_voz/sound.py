from __future__ import annotations

import io
import logging
import math
import subprocess
import wave
from pathlib import Path

import numpy as np

from .config import app_data_dir, is_macos, is_windows

try:
    import winsound
except Exception:  # pragma: no cover
    winsound = None

LOG = logging.getLogger(__name__)
_SR = 24_000
_MACOS_SHUTTER = Path(
    "/System/Library/Components/CoreAudio.component/Contents/"
    "SharedSupport/SystemSounds/system/Screen Capture.aif"
)


def _sintetizar_obturador_wav() -> bytes:
    """Sintetiza un clic sutil de obturador (~85 ms) 100 % en memoria."""
    dur = 0.085
    n = int(dur * _SR)
    t = np.arange(n, dtype=np.float32) / float(_SR)
    rng = np.random.default_rng(1337)

    # 1. Impulso breve tipo obturador mecánico (primeros 16 ms).
    ruido = rng.normal(0.0, 1.0, n).astype(np.float32)
    env_clic = np.exp(-t / 0.0045)
    clic = 0.24 * ruido * env_clic

    # 2. Segundo micro-clic a los 24 ms (cierre de cortinilla) + timbre vítreo suave.
    t2 = np.maximum(0.0, t - 0.024)
    activo2 = (t >= 0.024).astype(np.float32)
    env2 = activo2 * np.exp(-t2 / 0.012)
    timbre = 0.22 * env2 * (
        0.72 * np.sin(math.tau * 1318.5 * t2) + 0.28 * np.sin(math.tau * 1975.5 * t2)
    )

    buf = clic + timbre
    pico = float(np.max(np.abs(buf))) if buf.size else 0.0
    if pico > 0.75:
        buf *= 0.75 / pico
    pcm = np.clip(buf * 32767.0, -32768.0, 32767.0).astype(np.int16)

    out = io.BytesIO()
    with wave.open(out, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_SR)
        wf.writeframes(pcm.tobytes())
    return out.getvalue()


class ShutterSound:
    """Sonido de obturador ligero y no bloqueante para Windows y macOS."""

    def __init__(self, habilitado: bool = True) -> None:
        self.habilitado = habilitado
        self._wav_bytes: bytes = b""
        self._macos_sound_file: Path | None = None
        try:
            self._wav_bytes = _sintetizar_obturador_wav()
            if is_macos():
                if _MACOS_SHUTTER.exists():
                    self._macos_sound_file = _MACOS_SHUTTER
                else:
                    cache = app_data_dir() / "shutter.wav"
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    cache.write_bytes(self._wav_bytes)
                    self._macos_sound_file = cache
        except Exception:
            LOG.debug("No se pudo preparar el sonido de obturador", exc_info=True)

    def reproducir(self) -> None:
        if not self.habilitado:
            return
        if is_windows() and winsound is not None and self._wav_bytes:
            try:
                winsound.PlaySound(
                    self._wav_bytes,
                    winsound.SND_MEMORY | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
                )
            except Exception:
                LOG.debug("Error reproduciendo obturador en Windows", exc_info=True)
            return

        if is_macos() and self._macos_sound_file is not None:
            try:
                subprocess.Popen(
                    ["/usr/bin/afplay", "-v", "0.55", str(self._macos_sound_file)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                LOG.debug("Error reproduciendo obturador en macOS", exc_info=True)
