from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import threading
import time

from .config import is_macos, is_windows

LOG = logging.getLogger(__name__)

# Color del halo de captura: cian cristalino (#7CEBFF) en formato COLORREF (0x00BBGGRR).
_WIN_COLORREF = 0x00FFEB7C
_BORDER_PX = 5
_DURATION_S = 0.22
_STEPS = 14
_MAX_ALPHA = 215

# Estado estático para la clase de ventana Win32 (se registra una sola vez por proceso).
_WIN_CLASS_NAME = "CapturaVozEdgeFlash"
_WIN_CLASS_REGISTERED = False
_WIN_CLASS_LOCK = threading.Lock()
_WIN_WNDPROC_REF = None
_WIN_BRUSH_HANDLE = None


def _win32_setup_apis():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t

    user32.CreateWindowExW.argtypes = [
        wt.DWORD,
        wt.LPCWSTR,
        wt.LPCWSTR,
        wt.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wt.HWND,
        wt.HMENU,
        wt.HINSTANCE,
        wt.LPVOID,
    ]
    user32.CreateWindowExW.restype = wt.HWND

    user32.SetLayeredWindowAttributes.argtypes = [
        wt.HWND,
        wt.COLORREF,
        wt.BYTE,
        wt.DWORD,
    ]
    user32.SetLayeredWindowAttributes.restype = wt.BOOL

    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL

    user32.UpdateWindow.argtypes = [wt.HWND]
    user32.UpdateWindow.restype = wt.BOOL

    user32.DestroyWindow.argtypes = [wt.HWND]
    user32.DestroyWindow.restype = wt.BOOL

    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int

    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wt.MSG),
        wt.HWND,
        wt.UINT,
        wt.UINT,
        wt.UINT,
    ]
    user32.PeekMessageW.restype = wt.BOOL

    user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.TranslateMessage.restype = wt.BOOL

    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t

    gdi32.CreateSolidBrush.argtypes = [wt.COLORREF]
    gdi32.CreateSolidBrush.restype = wt.HBRUSH

    kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wt.HMODULE

    return user32, gdi32, kernel32


def _ensure_win32_class(user32, gdi32, kernel32) -> int:
    global _WIN_CLASS_REGISTERED, _WIN_WNDPROC_REF, _WIN_BRUSH_HANDLE
    hinstance = kernel32.GetModuleHandleW(None)
    if _WIN_CLASS_REGISTERED:
        return hinstance

    with _WIN_CLASS_LOCK:
        if _WIN_CLASS_REGISTERED:
            return hinstance

        wndproc_type = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM
        )

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.UINT),
                ("style", wt.UINT),
                ("lpfnWndProc", wndproc_type),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wt.HINSTANCE),
                ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE),
                ("hbrBackground", wt.HBRUSH),
                ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR),
                ("hIconSm", wt.HICON),
            ]

        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = wt.ATOM

        def _wnd_proc(hwnd, msg, wparam, lparam):
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        _WIN_WNDPROC_REF = wndproc_type(_wnd_proc)
        _WIN_BRUSH_HANDLE = gdi32.CreateSolidBrush(_WIN_COLORREF)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = _WIN_WNDPROC_REF
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = hinstance
        wc.hIcon = None
        wc.hCursor = None
        wc.hbrBackground = _WIN_BRUSH_HANDLE
        wc.lpszMenuName = None
        wc.lpszClassName = _WIN_CLASS_NAME
        wc.hIconSm = None

        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom and ctypes.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
            raise OSError(f"RegisterClassExW falló: {ctypes.get_last_error()}")
        _WIN_CLASS_REGISTERED = True
        return hinstance


def _win32_monitor_rects(user32, pantalla: str) -> list[tuple[int, int, int, int]]:
    """Devuelve lista de rectángulos (x, y, w, h) de los monitores capturados."""
    if pantalla == "principal":
        w = int(user32.GetSystemMetrics(0))  # SM_CXSCREEN
        h = int(user32.GetSystemMetrics(1))  # SM_CYSCREEN
        return [(0, 0, w, h)] if (w > 0 and h > 0) else []

    rects: list[tuple[int, int, int, int]] = []
    try:
        monitor_enum_proc = ctypes.WINFUNCTYPE(
            wt.BOOL,
            wt.HMONITOR,
            wt.HDC,
            ctypes.POINTER(wt.RECT),
            wt.LPARAM,
        )
        user32.EnumDisplayMonitors.argtypes = [
            wt.HDC,
            ctypes.POINTER(wt.RECT),
            monitor_enum_proc,
            wt.LPARAM,
        ]
        user32.EnumDisplayMonitors.restype = wt.BOOL

        def _cb(_hmon, _hdc, rect_ptr, _data):
            r = rect_ptr.contents
            w = r.right - r.left
            h = r.bottom - r.top
            if w > 0 and h > 0:
                rects.append((r.left, r.top, w, h))
            return True

        cb_ref = monitor_enum_proc(_cb)
        user32.EnumDisplayMonitors(None, None, cb_ref, 0)
    except Exception:
        LOG.debug("EnumDisplayMonitors falló; usando escritorio virtual", exc_info=True)

    if not rects:
        vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        if vw > 0 and vh > 0:
            rects.append((vx, vy, vw, vh))
    return rects


def _flash_windows(
    pantalla: str, rects: tuple[tuple[int, int, int, int], ...] | None = None
) -> None:
    """Muestra un pulso luminoso de 5 px alrededor de la(s) pantalla(s) en Windows.

    - 100 % click-through, no roba foco ni minimiza juegos/apps.
    - Sin bibliotecas GUI externas: solo 4 tiras nativas DWM que se destruyen al terminar
      (0 % CPU y 0 KB RAM en reposo).
    """
    user32, gdi32, kernel32 = _win32_setup_apis()
    hinstance = _ensure_win32_class(user32, gdi32, kernel32)
    target_rects = list(rects) if rects else _win32_monitor_rects(user32, pantalla)
    if not target_rects:
        return

    ws_popup = 0x80000000
    ws_ex_topmost = 0x00000008
    ws_ex_transparent = 0x00000020
    ws_ex_toolwindow = 0x00000080
    ws_ex_layered = 0x00080000
    ws_ex_noactivate = 0x08000000
    ex_style = (
        ws_ex_topmost
        | ws_ex_transparent
        | ws_ex_toolwindow
        | ws_ex_layered
        | ws_ex_noactivate
    )
    lwa_alpha = 0x00000002
    sw_shownoactivate = 4
    pm_remove = 0x0001

    b = _BORDER_PX
    strips: list[tuple[int, int, int, int]] = []
    for x, y, w, h in target_rects:
        if w <= b * 2 or h <= b * 2:
            continue
        strips.append((x, y, w, b))                       # borde superior
        strips.append((x, y + h - b, w, b))               # borde inferior
        strips.append((x, y + b, b, h - 2 * b))           # borde izquierdo
        strips.append((x + w - b, y + b, b, h - 2 * b))   # borde derecho

    hwnds: list[int] = []
    try:
        for sx, sy, sw, sh in strips:
            hwnd = user32.CreateWindowExW(
                ex_style,
                _WIN_CLASS_NAME,
                "",
                ws_popup,
                int(sx),
                int(sy),
                int(sw),
                int(sh),
                None,
                None,
                hinstance,
                None,
            )
            if hwnd:
                user32.SetLayeredWindowAttributes(hwnd, 0, _MAX_ALPHA, lwa_alpha)
                user32.ShowWindow(hwnd, sw_shownoactivate)
                user32.UpdateWindow(hwnd)
                hwnds.append(hwnd)

        if not hwnds:
            return

        msg = wt.MSG()
        step_sleep = _DURATION_S / float(_STEPS)
        for step in range(1, _STEPS + 1):
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, pm_remove):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            t = step / float(_STEPS)
            # Curva cúbica suave de desvanecimiento.
            alpha = max(0, int(round(_MAX_ALPHA * ((1.0 - t) ** 2.2))))
            for hwnd in hwnds:
                user32.SetLayeredWindowAttributes(hwnd, 0, alpha, lwa_alpha)
            time.sleep(step_sleep)
    finally:
        for hwnd in hwnds:
            try:
                user32.DestroyWindow(hwnd)
            except Exception:
                pass


# Referencias temporales de ventanas Cocoa en macOS durante los 240 ms del fade.
_MACOS_ACTIVE_WINDOWS: list = []


def _flash_macos_on_main(pantalla: str) -> None:
    """Pulso de borde cristalino GPU en macOS usando AppKit + CoreAnimation."""
    try:
        import AppKit  # type: ignore
        import Foundation  # type: ignore
    except Exception:
        return

    screens = list(AppKit.NSScreen.screens() or [])
    if not screens:
        return
    targets = [screens[0]] if pantalla == "principal" else screens

    created = []
    behavior = (
        AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
        | AppKit.NSWindowCollectionBehaviorStationary
        | AppKit.NSWindowCollectionBehaviorIgnoresCycle
    )
    border_color = AppKit.NSColor.colorWithRed_green_blue_alpha_(
        0.49, 0.92, 1.0, 0.92
    ).CGColor()

    for screen in targets:
        frame = screen.frame()
        win = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            frame,
            AppKit.NSWindowStyleMaskBorderless,
            AppKit.NSBackingStoreBuffered,
            False,
        )
        win.setOpaque_(False)
        win.setBackgroundColor_(AppKit.NSColor.clearColor())
        win.setHasShadow_(False)
        win.setIgnoresMouseEvents_(True)
        win.setLevel_(AppKit.NSStatusWindowLevel + 1)
        win.setCollectionBehavior_(behavior)
        win.setReleasedWhenClosed_(False)

        view = win.contentView()
        view.setWantsLayer_(True)
        layer = view.layer()
        if layer is not None:
            layer.setBorderWidth_(float(_BORDER_PX + 1))
            layer.setBorderColor_(border_color)
            layer.setCornerRadius_(10.0)

        win.setAlphaValue_(0.90)
        win.orderFrontRegardless()
        created.append(win)

    if not created:
        return

    _MACOS_ACTIVE_WINDOWS.extend(created)

    def _cleanup() -> None:
        for win in created:
            try:
                win.orderOut_(None)
                win.close()
            except Exception:
                pass
            try:
                _MACOS_ACTIVE_WINDOWS.remove(win)
            except ValueError:
                pass

    AppKit.NSAnimationContext.beginGrouping()
    ctx = AppKit.NSAnimationContext.currentContext()
    ctx.setDuration_(_DURATION_S + 0.02)
    ctx.setCompletionHandler_(_cleanup)
    for win in created:
        win.animator().setAlphaValue_(0.0)
    AppKit.NSAnimationContext.endGrouping()

    # Salvaguarda por si el completionHandler no dispara en algún entorno.
    Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
        _DURATION_S + 0.15, False, lambda _t: _cleanup()
    )


class CaptureFlashEffect:
    """Efecto visual minimalista y no invasivo (borde luminoso de 220 ms).

    Costo en reposo: 0 % CPU y 0 KB RAM.
    Costo en captura: 0 ms de latencia añadida (corre en paralelo después de capturar).
    """

    def __init__(self, habilitado: bool = True) -> None:
        self.habilitado = habilitado
        self._busy = threading.Lock()

    def mostrar(
        self,
        pantalla: str = "todas",
        rects: tuple[tuple[int, int, int, int], ...] | None = None,
    ) -> None:
        if not self.habilitado:
            return

        if is_windows():
            if not self._busy.acquire(blocking=False):
                return

            def _worker() -> None:
                try:
                    _flash_windows(pantalla, rects)
                except Exception:
                    LOG.debug("Error mostrando efecto visual en Windows", exc_info=True)
                finally:
                    self._busy.release()

            t = threading.Thread(target=_worker, name="CapturaVozFlash", daemon=True)
            t.start()
            return

        if is_macos():
            try:
                from PyObjCTools import AppHelper  # type: ignore

                AppHelper.callAfter(_flash_macos_on_main, pantalla)
            except Exception:
                LOG.debug("Efecto visual en macOS no disponible en modo sin Cocoa", exc_info=True)
