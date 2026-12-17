from __future__ import annotations

import collections
import json
import logging
import queue
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

import numpy as np

from .config import Settings, is_macos, model_path
from .grammar import build_grammar_json, es_objetivo, get_profile

try:
    import sounddevice as sd
except Exception:  # pragma: no cover - sólo si falta PortAudio
    sd = None

try:
    from vosk import KaldiRecognizer, Model, SetLogLevel

    SetLogLevel(-1)
except Exception:  # pragma: no cover
    KaldiRecognizer = Model = None
    SetLogLevel = None

SAMPLE_RATE = 16_000
BLOCK_SECONDS = 0.04  # 40 ms: respuesta 2.5x más rápida que bloques de 100 ms
BLOCK_SAMPLES = int(SAMPLE_RATE * BLOCK_SECONDS)
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class InputDevice:
    indice: int
    nombre: str
    host_api: str
    predeterminado: bool = False

    @property
    def etiqueta(self) -> str:
        nombre = " ".join(self.nombre.split())
        sufijo = " (predeterminado)" if self.predeterminado else ""
        return f"{nombre}{sufijo}"


@dataclass(frozen=True)
class DetectionEvent:
    word: str
    source: str  # "partial" | "final"
    confidence: float
    timestamp: float
    raw_text: str


def listar_microfonos() -> list[InputDevice]:
    if sd is None:
        return []
    dispositivos: list[InputDevice] = []
    vistos: set[str] = set()
    try:
        default = sd.default.device[0]
    except Exception:
        default = -1

    try:
        host_apis = sd.query_hostapis()
        for indice, info in enumerate(sd.query_devices()):
            if int(info.get("max_input_channels", 0)) <= 0:
                continue
            nombre = str(info.get("name", "")).strip()
            if not nombre:
                continue
            clave = nombre.casefold()
            if clave in vistos:
                continue
            vistos.add(clave)
            try:
                host = str(host_apis[int(info["hostapi"])]["name"])
            except Exception:
                host = ""
            dispositivos.append(
                InputDevice(indice, nombre, host, indice == default)
            )
    except Exception:
        LOG.exception("No se pudieron enumerar los micrófonos")

    dispositivos.sort(key=lambda d: (not d.predeterminado, d.nombre.casefold()))
    return dispositivos


def _resolver_microfono(seleccion: str | None) -> int | None:
    if sd is None:
        raise RuntimeError("El sistema de audio (PortAudio) no está disponible.")
    if not seleccion:
        return None

    seleccion = str(seleccion).strip()
    dispositivos = sd.query_devices()
    candidatos: list[int] = []
    for indice, info in enumerate(dispositivos):
        if int(info.get("max_input_channels", 0)) <= 0:
            continue
        if str(info.get("name", "")).strip() == seleccion:
            candidatos.append(indice)
    if not candidatos:
        buscado = seleccion.casefold()
        for indice, info in enumerate(dispositivos):
            if int(info.get("max_input_channels", 0)) <= 0:
                continue
            if buscado in str(info.get("name", "")).casefold():
                candidatos.append(indice)
    if not candidatos:
        LOG.warning("Micrófono «%s» no encontrado; usando predeterminado.", seleccion)
        return None
    try:
        predeterminado = sd.default.device[0]
    except Exception:
        predeterminado = -1
    return predeterminado if predeterminado in candidatos else candidatos[0]


@lru_cache(maxsize=8)
def _kernel_paso_bajo(origen: int, destino: int, taps: int = 31) -> np.ndarray:
    """Filtro FIR paso bajo (Hamming) para evitar aliasing al bajar a 16 kHz."""
    corte = 0.45 * (destino / float(origen))
    n = np.arange(taps, dtype=np.float64) - (taps - 1) / 2.0
    h = np.sinc(2.0 * corte * n) * np.hamming(taps)
    suma = float(np.sum(h))
    if suma != 0.0:
        h /= suma
    return h.astype(np.float32)


class Resampler:
    """Remuestreador anti-aliasing con cola continua para evitar clics entre bloques."""

    def __init__(self, origen: int, destino: int = SAMPLE_RATE) -> None:
        self.origen = origen
        self.destino = destino
        self._kernel = _kernel_paso_bajo(origen, destino) if origen > destino else None
        self._tail = np.zeros(0, dtype=np.float32)

    def process(self, datos: bytes) -> bytes:
        if self.origen == self.destino or not datos:
            return datos
        x = np.frombuffer(datos, dtype=np.int16).astype(np.float32)
        if x.size == 0:
            return b""
        if self._kernel is not None:
            pad_len = self._kernel.size - 1
            if self._tail.size == pad_len:
                buf = np.concatenate((self._tail, x))
                filtered = np.convolve(buf, self._kernel, mode="valid")
            else:
                filtered = np.convolve(x, self._kernel, mode="same")
            self._tail = x[-pad_len:].copy() if x.size >= pad_len else np.pad(x, (pad_len - x.size, 0))
            x = filtered
        cantidad = max(1, int(round(x.size * self.destino / self.origen)))
        posiciones = np.linspace(0.0, max(0, x.size - 1), cantidad, dtype=np.float64)
        base = np.arange(x.size, dtype=np.float64)
        resultado = np.interp(posiciones, base, x.astype(np.float64))
        return np.clip(resultado, -32768.0, 32767.0).astype(np.int16).tobytes()


class AudioPreprocessor:
    """Preprocesamiento continuo para voces graves, agudas, susurros, gritos y ruido.

    - Elimina DC y retumbe grave (< ~50 Hz) mediante media móvil con overlap continuo
      (sin clics en bordes y preservando voces masculinas graves).
    - Estima el piso de ruido ambiental de forma adaptativa.
    - Aplica AGC (Control Automático de Ganancia) + limitador suave (tanh) para que
      susurros, micrófonos lejanos o voces muy fuertes mantengan consonantes claras.
    """

    _HP_WINDOW = 160  # 10 ms a 16 kHz -> corte suave ~44 Hz, preserva >82% a 85 Hz

    def __init__(self) -> None:
        self._hp_tail = np.zeros(self._HP_WINDOW - 1, dtype=np.float32)
        self._noise_rms = 90.0
        self._gain = 1.2
        self._calibrated_frames = 0

    def reset(self) -> None:
        self._hp_tail.fill(0.0)
        self._gain = 1.2

    def process(self, pcm_16k: bytes) -> tuple[bytes, float, bool]:
        if not pcm_16k:
            return b"", 0.0, False
        x = np.frombuffer(pcm_16k, dtype=np.int16).astype(np.float32)
        if x.size == 0:
            return b"", 0.0, False

        # 1. Filtro paso alto continuo (overlap-save O(N) con cumsum).
        buf = np.concatenate((self._hp_tail, x))
        csum = np.empty(buf.size + 1, dtype=np.float64)
        csum[0] = 0.0
        np.cumsum(buf, out=csum[1:])
        w = self._HP_WINDOW
        moving_avg = ((csum[w:] - csum[:-w]) / float(w)).astype(np.float32)
        y = x - moving_avg
        tail_len = w - 1
        self._hp_tail = buf[-tail_len:].copy()

        # 2. Medición de energía y piso de ruido adaptativo.
        rms = float(np.sqrt(np.mean(np.square(y))))
        if self._calibrated_frames < 8:
            # Calibración rápida en los primeros ~320 ms para adaptarse al micrófono real.
            self._calibrated_frames += 1
            if self._calibrated_frames == 1:
                self._noise_rms = min(800.0, max(25.0, rms))
            else:
                self._noise_rms = 0.7 * self._noise_rms + 0.3 * min(1200.0, rms)

        threshold = max(38.0, self._noise_rms * 1.45)
        is_speech = rms > threshold

        if not is_speech:
            # En silencio o ruido de fondo estacionario, ajustar piso suavemente.
            alpha = 0.10 if rms < self._noise_rms else 0.025
            self._noise_rms = (1.0 - alpha) * self._noise_rms + alpha * min(2200.0, rms)
        elif rms < self._noise_rms * 2.2:
            # Si el ruido ambiental subió de forma sostenida, adaptarse muy lento.
            self._noise_rms = 0.996 * self._noise_rms + 0.004 * min(2200.0, rms)

        # 3. Control automático de ganancia (AGC) solo en voz activa.
        if is_speech and rms > 22.0:
            target = min(8.0, max(0.45, 3200.0 / rms))
            rate = 0.32 if target < self._gain else 0.24
            self._gain += rate * (target - self._gain)
        else:
            # Relajación suave hacia ganancia neutra en silencio.
            self._gain += 0.03 * (1.2 - self._gain)

        y = y * self._gain

        # 4. Limitador suave (soft-knee) para evitar distorsión de oclusivas c/p/t.
        scale = 28500.0
        y = scale * np.tanh(y / scale)
        out = np.clip(y, -32768.0, 32767.0).astype(np.int16).tobytes()
        return out, rms, is_speech


class KeywordSpotter:
    """Detector de «captura» de bajísima latencia (< 0.35 s) y CPU mínima (~0 % en reposo)."""

    _PREROLL_CHUNKS = 9       # 9 * 40 ms = 360 ms para no cortar nunca la sílaba «cap-»
    _IDLE_SLEEP_S = 1.4       # Tras 1.4 s de silencio total, pausa el decodificador Vosk
    _MAX_UTTERANCE_S = 22.0   # Reinicio preventivo en charlas largas continuas

    def __init__(
        self,
        model,
        sensibilidad: str = "normal",
        enfriamiento_segundos: float = 1.0,
        vad_sleep: bool = True,
    ) -> None:
        self._model = model
        self._grammar_json, self.grammar_size = build_grammar_json(model)
        self._profile = get_profile(sensibilidad)
        self._cooldown_s = max(0.4, float(enfriamiento_segundos))
        self._vad_sleep = vad_sleep

        self._pre = AudioPreprocessor()
        self._rec = self._new_recognizer()
        self._preroll: collections.deque[bytes] = collections.deque(
            maxlen=self._PREROLL_CHUNKS
        )

        self._sleeping = False
        self._last_voice_ts = 0.0
        self._awake_since = 0.0
        self._cooldown_until = 0.0
        self._partial_streak = 0

    def _new_recognizer(self):
        rec = KaldiRecognizer(self._model, SAMPLE_RATE, self._grammar_json)
        rec.SetWords(True)
        return rec

    def set_sensibilidad(self, sensibilidad: str) -> None:
        self._profile = get_profile(sensibilidad)
        self._partial_streak = 0

    def set_enfriamiento(self, segundos: float) -> None:
        self._cooldown_s = max(0.4, float(segundos))

    def reset(self) -> None:
        self._partial_streak = 0
        self._preroll.clear()
        self._pre.reset()
        try:
            self._rec.Reset()
        except Exception:
            self._rec = self._new_recognizer()

    def _trigger(
        self, word: str, source: str, confidence: float, now: float, raw_text: str
    ) -> DetectionEvent:
        self._partial_streak = 0
        self._cooldown_until = now + self._cooldown_s
        self._preroll.clear()
        try:
            self._rec.Reset()
        except Exception:
            self._rec = self._new_recognizer()
        self._awake_since = now
        return DetectionEvent(
            word=word,
            source=source,
            confidence=confidence,
            timestamp=now,
            raw_text=raw_text,
        )

    def _decode_chunk(self, proc: bytes, now: float) -> DetectionEvent | None:
        profile = self._profile
        finished = self._rec.AcceptWaveform(proc)
        if finished:
            self._partial_streak = 0
            res = json.loads(self._rec.Result())
            raw_text = str(res.get("text", "")).strip()
            for item in res.get("result") or ():
                word = str(item.get("word", "")).strip()
                conf = float(item.get("conf", 0.0))
                if es_objetivo(word, profile) and conf >= profile.final_min_conf:
                    return self._trigger(word, "final", conf, now, raw_text)
            return None

        partial = str(json.loads(self._rec.PartialResult()).get("partial", "")).strip()
        if not partial:
            self._partial_streak = 0
            return None

        tokens = partial.split()
        hit_idx = -1
        hit_tok = ""
        for idx, tok in enumerate(tokens):
            if es_objetivo(tok, profile):
                hit_idx = idx
                hit_tok = tok
                break

        if hit_idx >= 0:
            self._partial_streak += 1
            # Si ya hay otra palabra detrás («captura por favor»), la palabra ya cerró.
            followed = hit_idx < len(tokens) - 1
            needed = (
                max(2, profile.partial_stable_chunks - 1)
                if (followed and profile.name == "estricta")
                else (1 if followed else profile.partial_stable_chunks)
            )
            if self._partial_streak >= needed:
                return self._trigger(hit_tok, "partial", 0.90, now, partial)
        else:
            self._partial_streak = 0
        return None

    def feed(self, pcm_16k: bytes, now: float | None = None) -> DetectionEvent | None:
        """Procesa un bloque PCM 16 kHz int16 mono (40 ms) y devuelve evento si detecta «captura»."""
        if not pcm_16k:
            return None
        ts = time.monotonic() if now is None else now
        if self._last_voice_ts == 0.0:
            self._last_voice_ts = ts
            self._awake_since = ts

        proc, _rms, is_speech = self._pre.process(pcm_16k)
        if not proc:
            return None

        # Durante el enfriamiento tras una captura, no disparar de nuevo.
        if ts < self._cooldown_until:
            self._partial_streak = 0
            self._preroll.append(proc)
            return None

        if is_speech:
            self._last_voice_ts = ts
            if self._sleeping:
                self._sleeping = False
                self._awake_since = ts
                # Inyectar pre-roll (360 ms) para no perder nunca la consonante inicial.
                for prev in list(self._preroll):
                    event = self._decode_chunk(prev, ts)
                    if event is not None:
                        return event
                self._preroll.clear()
            return self._decode_chunk(proc, ts)

        # No hubo energía vocal en este bloque.
        if self._sleeping:
            self._preroll.append(proc)
            return None

        # Mantener despierto un momento tras hablar para completar la última sílaba.
        event = self._decode_chunk(proc, ts)
        if event is not None:
            return event

        if self._vad_sleep and (ts - self._last_voice_ts) >= self._IDLE_SLEEP_S:
            # Vaciar resultado pendiente antes de dormir por si «captura» quedó al borde.
            try:
                final_res = json.loads(self._rec.FinalResult())
                raw_text = str(final_res.get("text", "")).strip()
                for item in final_res.get("result") or ():
                    word = str(item.get("word", "")).strip()
                    conf = float(item.get("conf", 0.0))
                    if es_objetivo(word, self._profile) and conf >= self._profile.final_min_conf:
                        return self._trigger(word, "final", conf, ts, raw_text)
            except Exception:
                pass
            self._partial_streak = 0
            try:
                self._rec.Reset()
            except Exception:
                self._rec = self._new_recognizer()
            self._sleeping = True
            self._preroll.clear()
            self._preroll.append(proc)
            return None

        # En charlas continuas muy largas, refrescar estado para mantener RAM plana.
        if (ts - self._awake_since) >= self._MAX_UTTERANCE_S and self._partial_streak == 0:
            try:
                self._rec.Reset()
            except Exception:
                self._rec = self._new_recognizer()
            self._awake_since = ts

        return None


class AudioInput:
    """Captura de micrófono mono 16 kHz compatible con Windows (WASAPI/MME) y macOS (CoreAudio)."""

    def __init__(self, seleccion: str | None) -> None:
        if sd is None:
            raise RuntimeError("No se encontró el componente de audio (PortAudio).")
        self.stream = None
        self.capture_rate = SAMPLE_RATE
        self.device_index = _resolver_microfono(seleccion)
        self._cola: queue.Queue[bytes] = queue.Queue(maxsize=40)
        errores: list[str] = []

        # CoreAudio en macOS suele preferir 16 kHz o 48 kHz; probamos 16 kHz primero para 0 remuestreo.
        for frecuencia in (16_000, 48_000, 44_100):
            stream = None
            bloques = max(1, int(round(frecuencia * BLOCK_SECONDS)))

            def callback(indata, frames, tiempo, estado):
                try:
                    dato = bytes(indata)
                    try:
                        self._cola.put_nowait(dato)
                    except queue.Full:
                        try:
                            self._cola.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            self._cola.put_nowait(dato)
                        except queue.Full:
                            pass
                except Exception:
                    pass

            try:
                stream = sd.RawInputStream(
                    device=self.device_index,
                    samplerate=frecuencia,
                    channels=1,
                    dtype="int16",
                    blocksize=bloques,
                    latency="low",
                    callback=callback,
                )
                stream.start()
            except Exception as exc:
                errores.append(f"{frecuencia} Hz: {exc}")
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
                continue
            self.stream = stream
            self.capture_rate = frecuencia
            break

        if self.stream is None:
            detalle = " | ".join(errores[-2:]) if errores else "sin detalle"
            if is_macos():
                ayuda = (
                    "Revisa Ajustes del Sistema → Privacidad y seguridad → Micrófono "
                    "y concede permiso a CapturaVoz o a tu terminal."
                )
            else:
                ayuda = (
                    "Revisa Privacidad del micrófono en Windows o elige otro dispositivo."
                )
            raise RuntimeError(f"No se pudo abrir el micrófono. {ayuda} ({detalle})")

        self._resampler = Resampler(self.capture_rate, SAMPLE_RATE)

        try:
            idx = self.device_index
            if idx is None:
                idx = sd.default.device[0]
            info = sd.query_devices(idx if idx is not None else None, "input")
            self.device_name = str(info.get("name", "Micrófono"))
        except Exception:
            self.device_name = "Micrófono"

        LOG.info(
            "Micrófono activo: %s (%d Hz, bloques %d ms)",
            self.device_name,
            self.capture_rate,
            int(BLOCK_SECONDS * 1000),
        )

    def read(self, timeout: float = 0.25) -> bytes:
        if self.stream is None:
            return b""
        try:
            raw = self._cola.get(timeout=timeout)
        except queue.Empty:
            return b""
        return self._resampler.process(raw)

    def is_active(self) -> bool:
        try:
            return bool(self.stream is not None and self.stream.active)
        except Exception:
            return False

    def close(self) -> None:
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                LOG.debug("Error cerrando el micrófono", exc_info=True)
            self.stream = None
        while True:
            try:
                self._cola.get_nowait()
            except queue.Empty:
                break


class BackgroundVoiceListener:
    """Hilo daemon ligero que vive en segundo plano y dispara el callback al oír «captura»."""

    def __init__(
        self,
        settings: Settings,
        on_trigger: Callable[[DetectionEvent], None],
        on_ready: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._settings = settings
        self._on_trigger = on_trigger
        self._on_ready = on_ready
        self._on_error = on_error

        self._stop_evt = threading.Event()
        self._pause_evt = threading.Event()
        self._reload_mic_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._spotter: KeywordSpotter | None = None
        self._lock = threading.Lock()
        self.device_name: str = ""

    @property
    def paused(self) -> bool:
        return self._pause_evt.is_set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="CapturaVozListener",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.5) -> None:
        self._stop_evt.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._pause_evt.set()
        else:
            self._pause_evt.clear()

    def update_sensibilidad(self, sensibilidad: str) -> None:
        with self._lock:
            self._settings.sensibilidad = sensibilidad
            if self._spotter is not None:
                self._spotter.set_sensibilidad(sensibilidad)

    def update_enfriamiento(self, segundos: float) -> None:
        with self._lock:
            self._settings.enfriamiento_segundos = segundos
            if self._spotter is not None:
                self._spotter.set_enfriamiento(segundos)

    def switch_microphone(self, nombre: str | None) -> None:
        with self._lock:
            self._settings.microfono = nombre
        self._reload_mic_evt.set()

    def _run(self) -> None:
        if Model is None or KaldiRecognizer is None:
            msg = "Falta el motor Vosk. Instala dependencias con: pip install -r requirements.txt"
            LOG.error(msg)
            if self._on_error:
                self._on_error(msg)
            return

        try:
            t0 = time.perf_counter()
            ruta_modelo = model_path()
            LOG.info("Cargando modelo Vosk ligero: %s", ruta_modelo)
            modelo = Model(str(ruta_modelo))
            with self._lock:
                self._spotter = KeywordSpotter(
                    modelo,
                    sensibilidad=self._settings.sensibilidad,
                    enfriamiento_segundos=self._settings.enfriamiento_segundos,
                )
            LOG.info(
                "Detector listo en %.2f s (gramática: %d palabras, bloques: %d ms)",
                time.perf_counter() - t0,
                self._spotter.grammar_size,
                int(BLOCK_SECONDS * 1000),
            )
        except Exception as exc:
            LOG.exception("Error cargando el modelo de voz")
            if self._on_error:
                self._on_error(str(exc))
            return

        micro: AudioInput | None = None
        was_paused = False
        error_reported = False

        try:
            while not self._stop_evt.is_set():
                # Abrir o reabrir el micrófono (soporta cambio en caliente y reconexión).
                if micro is None or self._reload_mic_evt.is_set() or not micro.is_active():
                    self._reload_mic_evt.clear()
                    if micro is not None:
                        micro.close()
                        micro = None
                    try:
                        with self._lock:
                            seleccion = self._settings.microfono
                        micro = AudioInput(seleccion)
                        self.device_name = micro.device_name
                        error_reported = False
                        if self._spotter is not None:
                            self._spotter.reset()
                        if self._on_ready:
                            self._on_ready(micro.device_name)
                    except Exception as exc:
                        if not error_reported:
                            LOG.error("Error abriendo micrófono: %s", exc)
                            if self._on_error:
                                self._on_error(str(exc))
                            error_reported = True
                        self._stop_evt.wait(2.0)
                        continue

                if self._pause_evt.is_set():
                    if not was_paused:
                        was_paused = True
                        if self._spotter is not None:
                            self._spotter.reset()
                    # Drenar cola sin procesar para ahorrar 100 % de CPU en pausa.
                    micro.read(timeout=0.15)
                    continue
                elif was_paused:
                    was_paused = False
                    if self._spotter is not None:
                        self._spotter.reset()

                chunk = micro.read(timeout=0.25)
                if not chunk or self._spotter is None:
                    continue

                event = self._spotter.feed(chunk)
                if event is not None:
                    LOG.info(
                        "¡Palabra detectada! %r (%s, conf=%.2f, contexto=%r)",
                        event.word,
                        event.source,
                        event.confidence,
                        event.raw_text,
                    )
                    try:
                        self._on_trigger(event)
                    except Exception:
                        LOG.exception("Error ejecutando callback de captura")
        finally:
            if micro is not None:
                micro.close()
            LOG.info("Escucha en segundo plano detenida")
