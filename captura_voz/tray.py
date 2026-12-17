from __future__ import annotations

import logging
import threading
from typing import Callable

from PIL import Image, ImageDraw

from . import startup
from .config import APP_NAME, Settings, is_macos
from .detector import listar_microfonos

try:
    import pystray
    from pystray import Menu, MenuItem
except Exception:  # pragma: no cover
    pystray = None
    Menu = None
    MenuItem = None

LOG = logging.getLogger(__name__)


def render_tray_icon(estado: str = "listening") -> Image.Image:
    """Dibuja un icono minimalista de cámara + indicador de estado (64x64 RGBA)."""
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    colores_estado = {
        "listening": (86, 230, 255, 255),   # Cian vivo: escuchando «captura»
        "captured": (80, 245, 165, 255),    # Verde esmeralda: captura tomada
        "paused": (255, 195, 92, 255),      # Ámbar: en pausa
        "error": (255, 108, 108, 255),      # Rojo coral: error de micrófono
    }
    dot_color = colores_estado.get(estado, colores_estado["listening"])

    if is_macos():
        # Estilo limpio para barra de menú de macOS (legible en claro y oscuro).
        fg = (242, 245, 250, 255)
        bg = (22, 27, 38, 210)
        draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill=bg)
    else:
        # Estilo cristal oscuro para bandeja de Windows.
        fg = (245, 248, 255, 255)
        draw.rounded_rectangle(
            (3, 3, 61, 61),
            radius=15,
            fill=(18, 24, 38, 255),
            outline=(255, 255, 255, 70),
            width=2,
        )

    # Cuerpo de cámara minimalista.
    draw.rounded_rectangle((13, 21, 51, 47), radius=7, outline=fg, width=4)
    # Visor superior de la cámara.
    draw.rounded_rectangle((23, 15, 36, 21), radius=3, fill=fg)
    # Lente central.
    draw.ellipse((24, 26, 40, 42), outline=fg, width=4)
    draw.ellipse((29, 31, 35, 37), fill=dot_color)

    # Punto de estado en la esquina superior derecha.
    draw.ellipse((43, 7, 57, 21), fill=(15, 20, 32, 255))
    draw.ellipse((45, 9, 55, 19), fill=dot_color)
    return img


class TrayController:
    """Bandeja de sistema (Windows) / barra de menú (macOS) ultraligera con pystray."""

    def __init__(
        self,
        settings: Settings,
        get_status_text: Callable[[], str],
        is_paused: Callable[[], bool],
        on_toggle_pause: Callable[[], None],
        on_manual_capture: Callable[[], None],
        on_open_folder: Callable[[], None],
        on_set_screen: Callable[[str], None],
        on_set_sensitivity: Callable[[str], None],
        on_select_mic: Callable[[str | None], None],
        on_toggle_clipboard: Callable[[], None],
        on_toggle_sound: Callable[[], None],
        on_toggle_visual: Callable[[], None],
        on_toggle_startup: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        if pystray is None:
            raise RuntimeError("pystray no está instalado.")

        self._settings = settings
        self._get_status_text = get_status_text
        self._is_paused = is_paused
        self._on_toggle_pause = on_toggle_pause
        self._on_manual_capture = on_manual_capture
        self._on_open_folder = on_open_folder
        self._on_set_screen = on_set_screen
        self._on_set_sensitivity = on_set_sensitivity
        self._on_select_mic = on_select_mic
        self._on_toggle_clipboard = on_toggle_clipboard
        self._on_toggle_sound = on_toggle_sound
        self._on_toggle_visual = on_toggle_visual
        self._on_toggle_startup = on_toggle_startup
        self._on_quit = on_quit

        self._icons = {
            "listening": render_tray_icon("listening"),
            "captured": render_tray_icon("captured"),
            "paused": render_tray_icon("paused"),
            "error": render_tray_icon("error"),
        }
        self._state = "listening"
        self._flash_timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._mics_cache: list = []
        self._mics_cache_ts = 0.0
        self._tray = pystray.Icon(
            name=APP_NAME,
            icon=self._icons["listening"],
            title=f"{APP_NAME} · Escuchando «captura»",
            menu=self._build_menu(),
        )

    def _make_mic_action(self, nombre: str | None):
        def _select(_icon, _item) -> None:
            self._on_select_mic(nombre)

        return _select

    def _make_mic_checked(self, nombre: str | None):
        def _checked(_item) -> bool:
            return self._settings.microfono == nombre

        return _checked

    def _build_mic_items(self) -> list[MenuItem]:
        import time as _time

        ahora = _time.monotonic()
        if not self._mics_cache or (ahora - self._mics_cache_ts) > 5.0:
            self._mics_cache = listar_microfonos()
            self._mics_cache_ts = ahora

        items: list[MenuItem] = [
            MenuItem(
                "Predeterminado del sistema",
                self._make_mic_action(None),
                checked=self._make_mic_checked(None),
                radio=True,
            )
        ]
        for dev in self._mics_cache:
            nombre = dev.nombre
            items.append(
                MenuItem(
                    dev.etiqueta,
                    self._make_mic_action(nombre),
                    checked=self._make_mic_checked(nombre),
                    radio=True,
                )
            )
        return items

    def _build_menu(self) -> Menu:
        menu_items: list[MenuItem] = [
            MenuItem(
                lambda _item: self._get_status_text(),
                None,
                enabled=False,
            ),
            Menu.SEPARATOR,
            MenuItem(
                "Tomar captura ahora",
                lambda _icon, _item: self._on_manual_capture(),
                default=True,
            ),
            MenuItem(
                lambda _item: "Reanudar escucha" if self._is_paused() else "Pausar escucha",
                lambda _icon, _item: self._on_toggle_pause(),
            ),
            MenuItem(
                "Abrir carpeta de capturas",
                lambda _icon, _item: self._on_open_folder(),
            ),
            Menu.SEPARATOR,
            MenuItem(
                "Pantalla",
                Menu(
                    MenuItem(
                        "Todas las pantallas",
                        lambda _icon, _item: self._on_set_screen("todas"),
                        checked=lambda _item: self._settings.pantalla == "todas",
                        radio=True,
                    ),
                    MenuItem(
                        "Solo pantalla principal",
                        lambda _icon, _item: self._on_set_screen("principal"),
                        checked=lambda _item: self._settings.pantalla == "principal",
                        radio=True,
                    ),
                ),
            ),
            MenuItem(
                "Sensibilidad de voz",
                Menu(
                    MenuItem(
                        "Alta (máxima tolerancia a acentos/ruido)",
                        lambda _icon, _item: self._on_set_sensitivity("alta"),
                        checked=lambda _item: self._settings.sensibilidad == "alta",
                        radio=True,
                    ),
                    MenuItem(
                        "Normal (recomendada)",
                        lambda _icon, _item: self._on_set_sensitivity("normal"),
                        checked=lambda _item: self._settings.sensibilidad == "normal",
                        radio=True,
                    ),
                    MenuItem(
                        "Estricta (mínimos falsos positivos)",
                        lambda _icon, _item: self._on_set_sensitivity("estricta"),
                        checked=lambda _item: self._settings.sensibilidad == "estricta",
                        radio=True,
                    ),
                ),
            ),
            MenuItem(
                "Micrófono",
                Menu(self._build_mic_items),
            ),
            Menu.SEPARATOR,
            MenuItem(
                "Copiar captura al portapapeles",
                lambda _icon, _item: self._on_toggle_clipboard(),
                checked=lambda _item: self._settings.copiar_al_portapapeles,
            ),
            MenuItem(
                "Sonido al capturar",
                lambda _icon, _item: self._on_toggle_sound(),
                checked=lambda _item: self._settings.sonido_captura,
            ),
            MenuItem(
                "Efecto visual al capturar",
                lambda _icon, _item: self._on_toggle_visual(),
                checked=lambda _item: self._settings.efecto_visual,
            ),
        ]

        if startup.soportado():
            etiqueta_inicio = (
                "Iniciar con macOS" if is_macos() else "Iniciar con Windows"
            )
            menu_items.append(
                MenuItem(
                    etiqueta_inicio,
                    lambda _icon, _item: self._on_toggle_startup(),
                    checked=lambda _item: startup.activo(),
                )
            )

        menu_items.extend([
            Menu.SEPARATOR,
            MenuItem(
                "Salir",
                lambda _icon, _item: self._handle_quit(),
            ),
        ])
        return Menu(*menu_items)

    def _handle_quit(self) -> None:
        self._on_quit()
        self.stop()

    def set_state(self, state: str, tooltip: str | None = None) -> None:
        with self._lock:
            self._state = state
            icon_img = self._icons.get(state, self._icons["listening"])
            try:
                self._tray.icon = icon_img
                if tooltip:
                    self._tray.title = tooltip
                self._tray.update_menu()
            except Exception:
                pass

    def flash_captured(self) -> None:
        with self._lock:
            if self._flash_timer is not None:
                self._flash_timer.cancel()
            try:
                self._tray.icon = self._icons["captured"]
                self._tray.update_menu()
            except Exception:
                pass

            def _restore() -> None:
                with self._lock:
                    target = "paused" if self._is_paused() else self._state
                    try:
                        self._tray.icon = self._icons.get(target, self._icons["listening"])
                    except Exception:
                        pass

            self._flash_timer = threading.Timer(0.65, _restore)
            self._flash_timer.daemon = True
            self._flash_timer.start()

    def refresh_menu(self) -> None:
        try:
            self._tray.update_menu()
        except Exception:
            pass

    def run(self, setup: Callable[[], None] | None = None) -> None:
        def _setup(icon) -> None:
            icon.visible = True
            if setup is not None:
                setup()

        self._tray.run(setup=_setup)

    def stop(self) -> None:
        with self._lock:
            if self._flash_timer is not None:
                self._flash_timer.cancel()
                self._flash_timer = None
        try:
            self._tray.stop()
        except Exception:
            pass
