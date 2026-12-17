from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path

from .config import app_data_dir, is_windows

LOG = logging.getLogger(__name__)
_WIN_MUTEX_NAME = "Local\\CapturaVozSingleInstance"
_ERROR_ALREADY_EXISTS = 183


class SingleInstanceLock:
    """Garantiza una sola instancia activa en Windows (Mutex) y macOS/POSIX (flock)."""

    def __init__(self) -> None:
        self._win_handle: int | None = None
        self._lock_fp = None
        self._lock_path: Path | None = None

    def acquire(self) -> bool:
        if is_windows():
            return self._acquire_windows()
        return self._acquire_posix()

    def _acquire_windows(self) -> bool:
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_bool,
                ctypes.c_wchar_p,
            ]
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool

            handle = kernel32.CreateMutexW(None, False, _WIN_MUTEX_NAME)
            if not handle:
                return True
            if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                return False
            self._win_handle = int(handle)
            return True
        except Exception:
            LOG.debug("No se pudo crear el mutex en Windows", exc_info=True)
            return True

    def _acquire_posix(self) -> bool:
        try:
            import fcntl

            lock_dir = app_data_dir()
            lock_dir.mkdir(parents=True, exist_ok=True)
            self._lock_path = lock_dir / "captura_voz.lock"
            fp = open(self._lock_path, "w", encoding="utf-8")
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fp.close()
                return False
            fp.write(str(os.getpid()))
            fp.flush()
            self._lock_fp = fp
            return True
        except Exception:
            LOG.debug("No se pudo crear el lock POSIX", exc_info=True)
            return True

    def release(self) -> None:
        if self._win_handle is not None:
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                kernel32.CloseHandle.restype = ctypes.c_bool
                kernel32.CloseHandle(ctypes.c_void_p(self._win_handle))
            except Exception:
                pass
            self._win_handle = None

        if self._lock_fp is not None:
            try:
                import fcntl

                fcntl.flock(self._lock_fp.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self._lock_fp.close()
            except Exception:
                pass
            self._lock_fp = None
            if self._lock_path is not None:
                try:
                    self._lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
