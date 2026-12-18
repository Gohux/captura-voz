from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

from . import __version__, startup
from .capture import CaptureResult, ScreenCapturer, abrir_carpeta_capturas
from .config import APP_NAME, load_settings, save_settings, setup_logging
from .detector import BackgroundVoiceListener, DetectionEvent, listar_microfonos
from .instance import SingleInstanceLock
from .sound import ShutterSound
from .visual import CaptureFlashEffect

LOG = logging.getLogger(__name__)


class CapturaVozApp:
    """Aplicación ligera siempre en segundo plano: dices «captura» y toma la pantalla."""

    def __init__(self, headless: bool = False) -> None:
        self.settings, self.config_file = load_settings()
        self.capturer = ScreenCapturer()
        self.sound = ShutterSound(self.settings.sonido_captura)
        self.flash = CaptureFlashEffect(self.settings.efecto_visual)
        self.headless = headless

        self._lock = threading.Lock()
        self._capture_count = 0
        self._last_error = ""
        self._mic_name = ""
        self._stop_event = threading.Event()
        self._tray = None

        self.listener = BackgroundVoiceListener(
            settings=self.settings,
            on_trigger=self._on_voice_trigger,
            on_ready=self._on_listener_ready,
            on_error=self._on_listener_error,
        )

    def _status_text(self) -> str:
        with self._lock:
            if self._last_error:
                return f"Error: {self._last_error[:48]}"
            if self.listener.paused:
                return "En pausa · clic en Reanudar"
            sufijo = (
                f" · {self._capture_count} captura"
                f"{'s' if self._capture_count != 1 else ''}"
                if self._capture_count > 0
                else ""
            )
            return f"Escuchando «captura»{sufijo}"

    def _on_listener_ready(self, mic_name: str) -> None:
        with self._lock:
            self._mic_name = mic_name
            self._last_error = ""
        LOG.info("Listo y escuchando «captura» en micrófono: %s", mic_name)
        if self._tray is not None:
            estado = "paused" if self.listener.paused else "listening"
            self._tray.set_state(estado, f"{APP_NAME} · Escuchando «captura»")

    def _on_listener_error(self, message: str) -> None:
        with self._lock:
            self._last_error = message
        LOG.error("Error de audio: %s", message)
        if self._tray is not None:
            self._tray.set_state("error", f"{APP_NAME} · {message[:60]}")

    def _on_voice_trigger(self, event: DetectionEvent) -> None:
        self._take_screenshot(source=f"voz:{event.word}/{event.source}")

    def _take_screenshot(self, source: str = "manual") -> CaptureResult:
        # 1) Capturar píxeles PRIMERO (máxima velocidad, < 35 ms en Windows).
        result = self.capturer.capturar(
            self.settings,
            on_saved=self._on_capture_saved,
            sync=False,
        )
        # 2) Efecto visual no invasivo y obturador después de agarrar píxeles (0 ms extra).
        if result.ok:
            self.flash.mostrar(self.settings.pantalla)
            self.sound.reproducir()
            with self._lock:
                self._capture_count += 1
            LOG.info(
                "Captura #%d disparada (%s) en %.0f ms -> %s",
                self._capture_count,
                source,
                result.capture_ms,
                result.path,
            )
            if self._tray is not None:
                self._tray.flash_captured()
        return result

    def _on_capture_saved(self, result: CaptureResult) -> None:
        if not result.ok and result.error:
            with self._lock:
                self._last_error = result.error
            if self._tray is not None:
                self._tray.set_state("error", f"{APP_NAME} · {result.error[:60]}")

    def _toggle_pause(self) -> None:
        nuevo = not self.listener.paused
        self.listener.set_paused(nuevo)
        LOG.info("Escucha %s", "pausada" if nuevo else "reanudada")
        if self._tray is not None:
            if nuevo:
                self._tray.set_state("paused", f"{APP_NAME} · En pausa")
            else:
                self._tray.set_state("listening", f"{APP_NAME} · Escuchando «captura»")

    def _open_folder(self) -> None:
        abrir_carpeta_capturas(self.settings.ruta_capturas())

    def _set_screen(self, pantalla: str) -> None:
        self.settings.pantalla = pantalla
        self.settings.normalizar()
        save_settings(self.settings, self.config_file)
        if self._tray is not None:
            self._tray.refresh_menu()

    def _set_sensitivity(self, sensibilidad: str) -> None:
        self.settings.sensibilidad = sensibilidad
        self.settings.normalizar()
        self.listener.update_sensibilidad(self.settings.sensibilidad)
        save_settings(self.settings, self.config_file)
        LOG.info("Sensibilidad cambiada a: %s", self.settings.sensibilidad)
        if self._tray is not None:
            self._tray.refresh_menu()

    def _select_mic(self, nombre: str | None) -> None:
        self.settings.microfono = nombre
        self.settings.normalizar()
        save_settings(self.settings, self.config_file)
        self.listener.switch_microphone(self.settings.microfono)
        if self._tray is not None:
            self._tray.refresh_menu()

    def _toggle_clipboard(self) -> None:
        self.settings.copiar_al_portapapeles = not self.settings.copiar_al_portapapeles
        save_settings(self.settings, self.config_file)
        if self._tray is not None:
            self._tray.refresh_menu()

    def _toggle_sound(self) -> None:
        self.settings.sonido_captura = not self.settings.sonido_captura
        self.sound.habilitado = self.settings.sonido_captura
        save_settings(self.settings, self.config_file)
        if self._tray is not None:
            self._tray.refresh_menu()

    def _toggle_visual(self) -> None:
        self.settings.efecto_visual = not self.settings.efecto_visual
        self.flash.habilitado = self.settings.efecto_visual
        save_settings(self.settings, self.config_file)
        if self._tray is not None:
            self._tray.refresh_menu()

    def _toggle_startup(self) -> None:
        startup.activar(not startup.activo())
        if self._tray is not None:
            self._tray.refresh_menu()

    def shutdown(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        self.listener.stop()
        self.capturer.close(wait=True)

    def run(self) -> int:
        if not self.headless:
            try:
                from .tray import TrayController

                self._tray = TrayController(
                    settings=self.settings,
                    get_status_text=self._status_text,
                    is_paused=lambda: self.listener.paused,
                    on_toggle_pause=self._toggle_pause,
                    on_manual_capture=lambda: self._take_screenshot("bandeja"),
                    on_open_folder=self._open_folder,
                    on_set_screen=self._set_screen,
                    on_set_sensitivity=self._set_sensitivity,
                    on_select_mic=self._select_mic,
                    on_toggle_clipboard=self._toggle_clipboard,
                    on_toggle_sound=self._toggle_sound,
                    on_toggle_visual=self._toggle_visual,
                    on_toggle_startup=self._toggle_startup,
                    on_quit=self.shutdown,
                )
            except Exception as exc:
                LOG.warning(
                    "No se pudo iniciar la bandeja del sistema (%s); ejecutando en modo segundo plano sin icono.",
                    exc,
                )
                self._tray = None

        if self._tray is not None:
            try:
                self._tray.run(setup=self.listener.start)
            finally:
                self.shutdown()
            return 0

        # Modo headless puro (sin icono, ideal para consola o servicios).
        self.listener.start()
        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(0.4)
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()
        return 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="captura-voz",
        description="Escucha en segundo plano la palabra «captura» y toma captura de pantalla al instante.",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Ejecutar sin icono en la bandeja/barra de menú.",
    )
    parser.add_argument(
        "--probar-captura",
        action="store_true",
        help="Tomar una captura de prueba inmediata, medir latencia y salir.",
    )
    parser.add_argument(
        "--listar-microfonos",
        action="store_true",
        help="Mostrar los micrófonos disponibles y salir.",
    )
    parser.add_argument(
        "--verificar-modelo",
        action="store_true",
        help="Verificar que el modelo de voz incrustado y el detector cargan correctamente.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Mostrar registros detallados en consola.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{APP_NAME} {__version__}",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    setup_logging(verbose=args.verbose)

    if args.listar_microfonos:
        mics = listar_microfonos()
        if not mics:
            print("No se detectaron micrófonos disponibles.")
            return 1
        for dev in mics:
            print(f"[{dev.indice}] {dev.etiqueta} ({dev.host_api})")
        return 0

    if args.verificar_modelo:
        from vosk import Model, SetLogLevel

        from .config import model_path
        from .detector import KeywordSpotter

        SetLogLevel(-1)
        ruta = model_path()
        modelo = Model(str(ruta))
        spotter = KeywordSpotter(modelo)
        print(f"MODEL_OK | grammar={spotter.grammar_size} | path={ruta}")
        return 0

    if args.probar_captura:
        settings, _ = load_settings()
        capturer = ScreenCapturer()
        try:
            res = capturer.capturar(settings, sync=True)
        finally:
            capturer.close(wait=True)
        if res.ok and res.path is not None:
            print(f"OK | {res.capture_ms:.1f} ms | {res.path}")
            return 0
        print(f"ERROR | {res.error}", file=sys.stderr)
        return 1

    lock = SingleInstanceLock()
    if not lock.acquire():
        LOG.info("%s ya está en ejecución en segundo plano.", APP_NAME)
        return 0

    app = CapturaVozApp(headless=args.headless)

    def _handle_signal(_signum, _frame) -> None:
        app.shutdown()
        if app._tray is not None:
            app._tray.stop()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except Exception:
                pass

    try:
        return app.run()
    except Exception:
        LOG.exception("Error inesperado en %s", APP_NAME)
        return 1
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
