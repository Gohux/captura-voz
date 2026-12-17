from __future__ import annotations

import logging
import plistlib
import sys
from pathlib import Path

from .config import APP_NAME, BUNDLE_ID, is_frozen, is_macos, is_windows

LOG = logging.getLogger(__name__)

_WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_WIN_VALUE_NAME = APP_NAME


def _mac_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{BUNDLE_ID}.plist"


def _windows_command() -> str:
    if is_frozen():
        return f'"{Path(sys.executable).resolve()}"'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = Path(sys.executable)
    script = Path(__file__).resolve().parent.parent / "run.py"
    return f'"{pythonw}" "{script}"'


def _macos_program_args() -> list[str]:
    if is_frozen():
        return [str(Path(sys.executable).resolve())]
    script = Path(__file__).resolve().parent.parent / "run.py"
    return [str(Path(sys.executable).resolve()), str(script)]


def soportado() -> bool:
    return is_windows() or is_macos()


def activo() -> bool:
    if is_windows():
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY) as key:
                valor, _ = winreg.QueryValueEx(key, _WIN_VALUE_NAME)
                return bool(valor)
        except FileNotFoundError:
            return False
        except OSError:
            LOG.exception("No se pudo leer el inicio automático en Windows")
            return False

    if is_macos():
        return _mac_plist_path().exists()

    return False


def activar(habilitar: bool) -> bool:
    if is_windows():
        try:
            import winreg

            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER, _WIN_RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                if habilitar:
                    winreg.SetValueEx(
                        key, _WIN_VALUE_NAME, 0, winreg.REG_SZ, _windows_command()
                    )
                else:
                    try:
                        winreg.DeleteValue(key, _WIN_VALUE_NAME)
                    except FileNotFoundError:
                        pass
            LOG.info(
                "Inicio automático en Windows: %s",
                "activado" if habilitar else "desactivado",
            )
            return True
        except OSError:
            LOG.exception("No se pudo cambiar el inicio automático en Windows")
            return False

    if is_macos():
        plist_path = _mac_plist_path()
        try:
            if habilitar:
                plist_path.parent.mkdir(parents=True, exist_ok=True)
                data = {
                    "Label": BUNDLE_ID,
                    "ProgramArguments": _macos_program_args(),
                    "RunAtLoad": True,
                    "KeepAlive": False,
                    "ProcessType": "Interactive",
                }
                with open(plist_path, "wb") as fp:
                    plistlib.dump(data, fp)
            else:
                plist_path.unlink(missing_ok=True)
            LOG.info(
                "LaunchAgent en macOS (%s): %s",
                plist_path,
                "activado" if habilitar else "desactivado",
            )
            return True
        except OSError:
            LOG.exception("No se pudo cambiar LaunchAgent en macOS")
            return False

    return False
