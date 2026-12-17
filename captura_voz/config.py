from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import asdict, dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_NAME = "CapturaVoz"
BUNDLE_ID = "com.capturavoz.app"
MODEL_DIR_NAME = "vosk-model-small-es-0.42"
CONFIG_FILE_NAME = "config.json"


def is_windows() -> bool:
    return sys.platform == "win32"


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_frozen() -> bool:
    """True cuando corre empaquetado con PyInstaller."""
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """Carpeta donde vive el ejecutable (o la raíz del proyecto en desarrollo)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def bundle_dir() -> Path:
    """Carpeta de recursos internos (soporta PyInstaller onefile y .app en macOS)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass).resolve()
    if is_frozen() and is_macos():
        resources = Path(sys.executable).resolve().parent.parent / "Resources"
        if resources.is_dir():
            return resources
    return app_dir()


def app_data_dir() -> Path:
    """Directorio de datos persistentes del usuario (Windows y macOS)."""
    if is_windows():
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_NAME
    if is_macos():
        return Path.home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / APP_NAME


def log_dir() -> Path:
    if is_macos():
        return Path.home() / "Library" / "Logs" / APP_NAME
    return app_data_dir() / "logs"


def default_captures_dir() -> Path:
    return Path.home() / "Pictures" / "Capturas"


def model_path() -> Path:
    """Busca el modelo ligero de Vosk junto al ejecutable, dentro del .app o en AppData."""
    candidates: list[Path] = [
        app_dir() / "models" / MODEL_DIR_NAME,
        bundle_dir() / "models" / MODEL_DIR_NAME,
    ]
    if is_frozen() and is_macos():
        exe = Path(sys.executable).resolve()
        # CapturaVoz.app/Contents/MacOS/CapturaVoz -> carpeta padre de CapturaVoz.app
        candidates.append(exe.parent.parent / "Resources" / "models" / MODEL_DIR_NAME)
        candidates.append(exe.parent.parent.parent.parent / "models" / MODEL_DIR_NAME)
    candidates.append(app_data_dir() / "models" / MODEL_DIR_NAME)

    for candidate in candidates:
        if candidate.is_dir() and (candidate / "conf").is_dir():
            return candidate
    raise FileNotFoundError(
        "No se encontró el modelo de voz español de Vosk "
        f"({MODEL_DIR_NAME}). Ejecuta: python tools/download_model.py\n"
        f"Ruta esperada: {candidates[0]}"
    )


def _can_write(directory: Path) -> bool:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".captura_voz_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def config_path() -> Path:
    """Usa config.json portátil si es escribible (en macOS .app usa Application Support)."""
    if not (is_frozen() and is_macos()):
        preferred = app_dir() / CONFIG_FILE_NAME
        if preferred.exists() or _can_write(app_dir()):
            return preferred
    fallback = app_data_dir() / CONFIG_FILE_NAME
    fallback.parent.mkdir(parents=True, exist_ok=True)
    return fallback


def _to_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().casefold() in ("1", "true", "si", "sí", "yes", "on")
    if value is None:
        return default
    return bool(value)


@dataclass
class Settings:
    carpeta_capturas: str = ""
    pantalla: str = "todas"  # "todas" | "principal"
    sensibilidad: str = "normal"  # "alta" | "normal" | "estricta"
    enfriamiento_segundos: float = 1.0
    sonido_captura: bool = True
    efecto_visual: bool = True
    copiar_al_portapapeles: bool = True
    microfono: str | None = None
    compresion_png: int = 1  # 0 (sin compresión) .. 9 (máxima); 1 es ultra rápido

    def normalizar(self) -> None:
        self.carpeta_capturas = str(self.carpeta_capturas or "").strip()

        pantalla = str(self.pantalla or "todas").strip().casefold()
        self.pantalla = pantalla if pantalla in ("todas", "principal") else "todas"

        sens = str(self.sensibilidad or "normal").strip().casefold()
        self.sensibilidad = sens if sens in ("alta", "normal", "estricta") else "normal"

        try:
            self.enfriamiento_segundos = round(
                min(5.0, max(0.4, float(self.enfriamiento_segundos))), 2
            )
        except (TypeError, ValueError):
            self.enfriamiento_segundos = 1.0

        self.sonido_captura = _to_bool(self.sonido_captura, True)
        self.efecto_visual = _to_bool(self.efecto_visual, True)
        self.copiar_al_portapapeles = _to_bool(self.copiar_al_portapapeles, True)

        if self.microfono is not None:
            self.microfono = str(self.microfono).strip() or None

        try:
            self.compresion_png = min(9, max(0, int(self.compresion_png)))
        except (TypeError, ValueError):
            self.compresion_png = 1

    def ruta_capturas(self) -> Path:
        if self.carpeta_capturas:
            return Path(self.carpeta_capturas).expanduser()
        return default_captures_dir()


def _defaults_dict() -> dict:
    return asdict(Settings())


def load_settings() -> tuple[Settings, Path]:
    path = config_path()
    data = _defaults_dict()
    present_keys: set[str] = set()
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                present_keys = set(loaded.keys())
                for key in data:
                    if key in loaded:
                        data[key] = loaded[key]
        except (OSError, ValueError):
            logging.getLogger(__name__).exception("No se pudo leer %s", path)

    settings = Settings(**{key: data[key] for key in _defaults_dict()})
    settings.normalizar()

    if not path.exists() or not set(_defaults_dict()).issubset(present_keys):
        save_settings(settings, path)
    return settings, path


def save_settings(settings: Settings, path: Path | None = None) -> None:
    path = path or config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(asdict(settings), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        logging.getLogger(__name__).exception("No se pudo guardar %s", path)


def setup_logging(verbose: bool = False) -> Path:
    directory = log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    log_file = directory / "captura_voz.log"

    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler = RotatingFileHandler(
        log_file, maxBytes=512_000, backupCount=2, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    if not is_frozen() or verbose:
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        root.addHandler(console)
    return log_file
