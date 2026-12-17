from __future__ import annotations

import io
import math
import os
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from captura_voz.capture import ScreenCapturer
from captura_voz.config import Settings, model_path
from captura_voz.detector import (
    BLOCK_SAMPLES,
    SAMPLE_RATE,
    AudioPreprocessor,
    KeywordSpotter,
    Resampler,
)
from captura_voz.grammar import es_objetivo, get_profile
from captura_voz.instance import SingleInstanceLock
from captura_voz.sound import _sintetizar_obturador_wav
from captura_voz.tray import render_tray_icon


def _sapi_available() -> bool:
    return sys.platform == "win32"


def _tts_pcm16(text: str, rate: int = 0) -> bytes:
    """Sintetiza audio PCM 16 kHz int16 mono usando SAPI nativo de Windows vía PowerShell."""
    import subprocess

    fd, path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    safe_text = text.replace("'", "''")
    safe_path = path.replace("'", "''")
    ps_script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'es-*' } | Select-Object -First 1; "
        "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
        f"$s.Rate = {int(rate)}; "
        "$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono); "
        f"$s.SetOutputToWaveFile('{safe_path}', $fmt); "
        f"$s.Speak('{safe_text}'); "
        "$s.Dispose()"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        _ = res
        with wave.open(path, "rb") as wf:
            return wf.readframes(wf.getnframes())
    finally:
        if os.path.exists(path):
            os.remove(path)


def _trim_silence(pcm: bytes, thresh: int = 180) -> bytes:
    x = np.frombuffer(pcm, dtype=np.int16)
    nz = np.flatnonzero(np.abs(x) > thresh)
    if nz.size == 0:
        return pcm
    return x[max(0, int(nz[0]) - 160) : min(x.size, int(nz[-1]) + 160)].tobytes()


def _resample_factor(pcm: bytes, factor: float) -> bytes:
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    n = max(1, int(len(x) / factor))
    pos = np.linspace(0, len(x) - 1, n)
    y = np.interp(pos, np.arange(len(x)), x)
    return np.clip(y, -32768, 32767).astype(np.int16).tobytes()


def _scale_volume(pcm: bytes, gain: float) -> bytes:
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) * gain
    return np.clip(x, -32768, 32767).astype(np.int16).tobytes()


def _add_noise(pcm: bytes, snr_db: float, pre_ms: int = 200, post_ms: int = 700) -> tuple[bytes, float]:
    speech = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    sig_p = float(np.mean(speech ** 2)) + 1e-6
    noise_p = sig_p / (10.0 ** (snr_db / 10.0))
    pre = np.zeros(int(SAMPLE_RATE * pre_ms / 1000.0), dtype=np.float32)
    post = np.zeros(int(SAMPLE_RATE * post_ms / 1000.0), dtype=np.float32)
    full = np.concatenate((pre, speech, post))
    rng = np.random.default_rng(42)
    noise = rng.normal(0.0, math.sqrt(noise_p), size=full.shape).astype(np.float32)
    mixed = np.clip(full + noise, -32768, 32767).astype(np.int16).tobytes()
    speech_end_s = (pre.size + speech.size) / float(SAMPLE_RATE)
    return mixed, speech_end_s


def _pad(pcm: bytes, pre_ms: int = 200, post_ms: int = 700) -> tuple[bytes, float]:
    pre = b"\x00" * (int(SAMPLE_RATE * pre_ms / 1000.0) * 2)
    post = b"\x00" * (int(SAMPLE_RATE * post_ms / 1000.0) * 2)
    speech_end_s = (len(pre) + len(pcm)) / 32000.0
    return pre + pcm + post, speech_end_s


class CoreUnitsTest(unittest.TestCase):
    def test_settings_normalizacion(self) -> None:
        s = Settings(
            pantalla="invalida",
            sensibilidad="OTRA",
            enfriamiento_segundos=99.0,
            sonido_captura="no",  # type: ignore[arg-type]
            copiar_al_portapapeles="si",  # type: ignore[arg-type]
            compresion_png=42,
        )
        s.normalizar()
        self.assertEqual(s.pantalla, "todas")
        self.assertEqual(s.sensibilidad, "normal")
        self.assertEqual(s.enfriamiento_segundos, 5.0)
        self.assertFalse(s.sonido_captura)
        self.assertTrue(s.copiar_al_portapapeles)
        self.assertEqual(s.compresion_png, 9)

    def test_grammar_objetivos_y_rechazo_distractores(self) -> None:
        normal = get_profile("normal")
        alta = get_profile("alta")
        estricta = get_profile("estricta")

        self.assertTrue(es_objetivo("captura", normal))
        self.assertTrue(es_objetivo("capturas", normal))
        self.assertTrue(es_objetivo("capturar", normal))
        self.assertTrue(es_objetivo("catura", alta))
        self.assertTrue(es_objetivo("kaptura", alta))
        self.assertFalse(es_objetivo("capturar", estricta))

        for bad in ("factura", "cultura", "fractura", "cobertura", "cápsula", "capítulo", "captar", "satura"):
            self.assertFalse(es_objetivo(bad, normal), f"Falso positivo en normal: {bad}")
            self.assertFalse(es_objetivo(bad, alta), f"Falso positivo en alta: {bad}")
            self.assertFalse(es_objetivo(bad, estricta), f"Falso positivo en estricta: {bad}")

    def test_resampler_48k_y_44k(self) -> None:
        for sr in (48_000, 44_100):
            r = Resampler(sr, SAMPLE_RATE)
            n_in = int(sr * 0.04)
            t = np.arange(n_in, dtype=np.float32) / float(sr)
            pcm_in = (np.sin(2 * math.pi * 440.0 * t) * 12000).astype(np.int16).tobytes()
            pcm_out = r.process(pcm_in)
            out_samples = len(pcm_out) // 2
            self.assertAlmostEqual(out_samples, BLOCK_SAMPLES, delta=2)

    def test_preprocessor_susurro_y_grito(self) -> None:
        pre = AudioPreprocessor()
        t = np.arange(BLOCK_SAMPLES, dtype=np.float32) / float(SAMPLE_RATE)
        # Calibrar silencio inicial
        silence = np.zeros(BLOCK_SAMPLES, dtype=np.int16).tobytes()
        for _ in range(10):
            pre.process(silence)
        # Voz muy suave (susurro con DC offset)
        whisper = (np.sin(2 * math.pi * 300.0 * t) * 160 + 2500).astype(np.int16).tobytes()
        for _ in range(6):
            out, rms, is_speech = pre.process(whisper)
        self.assertTrue(is_speech)
        arr = np.frombuffer(out, dtype=np.int16).astype(np.float32)
        self.assertLess(abs(float(np.mean(arr))), 150.0)  # DC eliminado
        self.assertGreater(float(np.sqrt(np.mean(arr * arr))), 400.0)  # Ganancia elevada

    def test_obturador_wav_valido(self) -> None:
        wav = _sintetizar_obturador_wav()
        self.assertGreater(len(wav), 1000)
        with wave.open(io.BytesIO(wav), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertGreater(wf.getnframes(), 1000)

    def test_render_tray_icons(self) -> None:
        for state in ("listening", "captured", "paused", "error"):
            img = render_tray_icon(state)
            self.assertEqual(img.size, (64, 64))
            self.assertEqual(img.mode, "RGBA")

    def test_tray_controller_menu_valido(self) -> None:
        from captura_voz.tray import TrayController

        noop = lambda *a, **kw: None
        ctrl = TrayController(
            settings=Settings(),
            get_status_text=lambda: "Escuchando",
            is_paused=lambda: False,
            on_toggle_pause=noop,
            on_manual_capture=noop,
            on_open_folder=noop,
            on_set_screen=noop,
            on_set_sensitivity=noop,
            on_select_mic=noop,
            on_toggle_clipboard=noop,
            on_toggle_sound=noop,
            on_toggle_visual=noop,
            on_toggle_startup=noop,
            on_quit=noop,
        )
        # Fuerza la evaluación de todos los submenús (incluido Micrófono) y firmas pystray.
        items = list(ctrl._tray.menu.items)
        self.assertGreater(len(items), 5)
        mic_items = ctrl._build_mic_items()
        self.assertGreaterEqual(len(mic_items), 1)

    def test_efecto_visual_no_bloquea_y_no_falla(self) -> None:
        from captura_voz.visual import CaptureFlashEffect, _flash_windows

        if sys.platform == "win32":
            # Ejecución directa para garantizar 0 errores Win32/ctypes y cierre limpio.
            t_dir0 = time.perf_counter()
            _flash_windows("principal")
            anim_ms = (time.perf_counter() - t_dir0) * 1000.0
            self.assertLess(anim_ms, 600.0, f"Animación demasiado lenta: {anim_ms:.1f} ms")

        flash = CaptureFlashEffect(habilitado=True)
        t0 = time.perf_counter()
        flash.mostrar(pantalla="principal")
        call_ms = (time.perf_counter() - t0) * 1000.0
        # Debe retornar de inmediato (< 25 ms) para no agregar latencia a la captura.
        self.assertLess(call_ms, 25.0, f"flash.mostrar() bloqueó {call_ms:.1f} ms")
        # Esperar a que termine la animación de 220 ms y verificar limpieza del lock.
        time.sleep(0.35)
        self.assertTrue(flash._busy.acquire(blocking=False))
        flash._busy.release()
        print(f"\n[BENCH] Disparo efecto visual (no bloqueante): {call_ms:.2f} ms")

    def test_single_instance_lock(self) -> None:
        lock1 = SingleInstanceLock()
        lock2 = SingleInstanceLock()
        self.assertTrue(lock1.acquire())
        try:
            self.assertFalse(lock2.acquire())
        finally:
            lock1.release()
        self.assertTrue(lock2.acquire())
        lock2.release()

    def test_screen_capture_rapida_y_png_valido(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                carpeta_capturas=tmp,
                pantalla="principal",
                copiar_al_portapapeles=False,
                compresion_png=1,
            )
            capturer = ScreenCapturer()
            try:
                res = capturer.capturar(settings, sync=True)
            finally:
                capturer.close(wait=True)
            self.assertTrue(res.ok, res.error)
            self.assertIsNotNone(res.path)
            assert res.path is not None
            self.assertTrue(res.path.exists())
            self.assertLess(res.capture_ms, 500.0, f"Captura lenta: {res.capture_ms:.1f} ms")
            with Image.open(res.path) as img:
                self.assertGreater(img.width, 100)
                self.assertGreater(img.height, 100)
            print(f"\n[BENCH] Captura real pantalla principal: {res.capture_ms:.1f} ms ({img.width}x{img.height})")


class VoiceSpotterAcousticTest(unittest.TestCase):
    """Pruebas reales de reconocimiento, acentos, tonos, ruido, VAD y latencia < 1 s."""

    _model = None

    @classmethod
    def setUpClass(cls) -> None:
        import vosk

        vosk.SetLogLevel(-1)
        cls._model = vosk.Model(str(model_path()))

    def _run_stream(
        self,
        pcm: bytes,
        sensibilidad: str = "normal",
        enfriamiento: float = 1.0,
        vad_sleep: bool = True,
    ) -> tuple[list[tuple[float, str, str]], float]:
        spotter = KeywordSpotter(
            self._model,
            sensibilidad=sensibilidad,
            enfriamiento_segundos=enfriamiento,
            vad_sleep=vad_sleep,
        )
        chunk_bytes = BLOCK_SAMPLES * 2
        events: list[tuple[float, str, str]] = []
        t_cpu0 = time.perf_counter()
        t_sim = 10.0  # tiempo simulado en segundos
        for off in range(0, len(pcm), chunk_bytes):
            chunk = pcm[off : off + chunk_bytes]
            if len(chunk) < chunk_bytes:
                chunk = chunk + b"\x00" * (chunk_bytes - len(chunk))
            t_sim += BLOCK_SAMPLES / float(SAMPLE_RATE)
            ev = spotter.feed(chunk, now=t_sim)
            if ev is not None:
                events.append((t_sim - 10.0, ev.word, ev.source))
        cpu_s = time.perf_counter() - t_cpu0
        return events, cpu_s

    def test_acento_tono_velocidad_ruido_y_latencia_subsegundo(self) -> None:
        if not _sapi_available():
            self.skipTest("Pruebas TTS requieren SAPI en Windows")

        base = _trim_silence(_tts_pcm16("captura", 0))
        # Casos reales variados: tono, velocidad, volumen, acento, ruido y despertar desde sueño VAD.
        cases: list[tuple[str, bytes, float]] = [
            ("normal", *_pad(base)),
            ("pregunta", *_pad(_trim_silence(_tts_pcm16("¿captura?", 1)))),
            ("exclamacion", *_pad(_trim_silence(_tts_pcm16("¡captura!", 2)))),
            ("rapida_+5", *_pad(_trim_silence(_tts_pcm16("captura", 5)))),
            ("lenta_-4", *_pad(_trim_silence(_tts_pcm16("captura", -4)))),
            ("grave_0.75x", *_pad(_resample_factor(base, 0.75))),
            ("agudo_1.32x", *_pad(_resample_factor(base, 1.32))),
            ("susurro_tras_sueno_VAD", *_pad(_scale_volume(base, 0.08), pre_ms=2200, post_ms=700)),
            ("fuerte_3x", *_pad(_scale_volume(base, 3.0))),
            ("ruido_10dB", *_add_noise(base, 10.0)),
            ("ruido_5dB", *_add_noise(base, 5.0)),
            ("acento_catura", *_pad(_trim_silence(_tts_pcm16("catura", 0)))),
            ("acento_gaptura", *_pad(_trim_silence(_tts_pcm16("gaptura", 0)))),
            ("silabas_cap_tura", *_pad(_trim_silence(_tts_pcm16("cap tura", 2)))),
            ("en_frase_toma", *_pad(_trim_silence(_tts_pcm16("toma una captura ahora", 1)))),
            ("en_frase_porfa", *_pad(_trim_silence(_tts_pcm16("captura por favor", 0)))),
        ]

        latencies_ms: list[float] = []
        total_cpu = 0.0
        total_audio = 0.0

        print("\n[BENCH POSITIVOS]")
        for label, pcm, speech_end_s in cases:
            events, cpu_s = self._run_stream(pcm, sensibilidad="normal", vad_sleep=True)
            total_cpu += cpu_s
            total_audio += len(pcm) / 32000.0
            self.assertEqual(
                len(events),
                1,
                f"Caso {label!r}: se esperaba exactamente 1 disparo, se obtuvieron {events}",
            )
            hit_t, word, src = events[0]
            lat_ms = (hit_t - speech_end_s) * 1000.0
            latencies_ms.append(lat_ms)
            print(f"  OK {label:24s} -> {word:8s} ({src:7s}) lat={lat_ms:+6.0f} ms")
            self.assertLess(
                lat_ms,
                850.0,
                f"Latencia demasiado alta en {label!r}: {lat_ms:.0f} ms (> 850 ms)",
            )

        avg_lat = sum(latencies_ms) / len(latencies_ms)
        rtf = total_cpu / max(0.001, total_audio)
        print(f"==> POSITIVOS: {len(cases)}/{len(cases)} | latencia media={avg_lat:+.0f} ms | CPU RTF={rtf*100:.2f}%")
        self.assertLess(rtf, 0.08, f"CPU RTF demasiado alto: {rtf*100:.2f}%")

    def test_doble_captura_consecutiva(self) -> None:
        if not _sapi_available():
            self.skipTest("Pruebas TTS requieren SAPI en Windows")
        base = _trim_silence(_tts_pcm16("captura", 0))
        gap = b"\x00" * (int(SAMPLE_RATE * 1.6) * 2)  # 1.6 s entre ambas palabras (> 1.0 s cooldown)
        pcm = b"\x00" * (int(SAMPLE_RATE * 0.2) * 2) + base + gap + base + b"\x00" * (int(SAMPLE_RATE * 0.7) * 2)
        events, _ = self._run_stream(pcm, sensibilidad="normal", enfriamiento=1.0, vad_sleep=True)
        self.assertEqual(len(events), 2, f"Se esperaban 2 capturas consecutivas, hubo {events}")

    def test_cero_falsos_positivos_en_distractores_y_ruido(self) -> None:
        if not _sapi_available():
            self.skipTest("Pruebas TTS requieren SAPI en Windows")

        negatives = [
            ("factura", _tts_pcm16("necesito la factura del mes", 0)),
            ("factura_sola", _tts_pcm16("factura", 0)),
            ("cultura", _tts_pcm16("hablamos de cultura general", 0)),
            ("fractura", _tts_pcm16("tuvo una fractura en el brazo", 0)),
            ("cobertura", _tts_pcm16("necesito mejor cobertura de red", 0)),
            ("arquitectura", _tts_pcm16("arquitectura de microservicios", 0)),
            ("caricatura", _tts_pcm16("vi una caricatura graciosa", 0)),
            ("temperatura", _tts_pcm16("la temperatura está muy alta", 0)),
            ("estructura", _tts_pcm16("estructura de datos en python", 0)),
            ("apertura", _tts_pcm16("apertura de la tienda mañana", 0)),
            ("basura", _tts_pcm16("saca la basura por favor", 0)),
            ("pintura", _tts_pcm16("la pintura todavía está fresca", 0)),
            ("capsula", _tts_pcm16("cápsula del tiempo espacial", 0)),
            ("capitulo", _tts_pcm16("capítulo cinco de la serie", 0)),
            ("captar", _tts_pcm16("no logré captar la idea", 0)),
            ("captacion", _tts_pcm16("captación de clientes nuevos", 0)),
            ("capucha", _tts_pcm16("ponte la capucha porque llueve", 0)),
            ("satura", _tts_pcm16("la red se satura por la noche", 0)),
            ("conversacion", _tts_pcm16("hola buenos días cómo estás vamos a trabajar hoy", 0)),
            (
                "ruido_blanco",
                np.random.default_rng(7)
                .normal(0, 1800, SAMPLE_RATE * 2)
                .clip(-32768, 32767)
                .astype(np.int16)
                .tobytes(),
            ),
            (
                "silencio_largo_5s",
                np.zeros(SAMPLE_RATE * 5, dtype=np.int16).tobytes(),
            ),
        ]

        false_positives: list[str] = []
        idle_cpu_s = 0.0
        for label, raw in negatives:
            pcm, _ = _pad(_trim_silence(raw) if label != "silencio_largo_5s" else raw, 150, 600)
            events, cpu_s = self._run_stream(pcm, sensibilidad="normal", vad_sleep=True)
            if label == "silencio_largo_5s":
                idle_cpu_s = cpu_s
            if events:
                false_positives.append(f"{label}: {events}")

        print(f"\n[BENCH NEGATIVOS] Falsos positivos: {len(false_positives)}/{len(negatives)} | CPU en 5.75s de silencio={idle_cpu_s*1000:.1f} ms ({idle_cpu_s/5.75*100:.2f}% RTF)")
        self.assertEqual(false_positives, [], f"Hubo falsos positivos: {false_positives}")
        self.assertLess(idle_cpu_s, 0.15, f"Demasiado CPU en reposo: {idle_cpu_s*1000:.1f} ms")


if __name__ == "__main__":
    unittest.main(verbosity=2)
