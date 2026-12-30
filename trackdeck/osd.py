"""Zero-lag cross-platform on-screen display (OSD) notifications over fullscreen apps.

Linux:   python-dbus org.freedesktop.Notifications (sub-ms, in-place replace ID,
         transient, native progress bar hint) -> notify-send CLI fallback.
Windows: Native Win32 topmost click-through layered HUD pill (ctypes, no focus steal).
macOS:   osascript banner notification (throttled for discrete events).
"""
from __future__ import annotations

import platform
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, Optional

from .controller import run_cmd

_EXPIRE_MS = 1300
_MIN_INTERVAL_SEC = 0.045  # ~22 Hz max so notification daemons never lag


def _ascii_bar(percent: Optional[int], width: int = 12) -> str:
    if percent is None:
        return ""
    p = max(0, min(100, int(percent)))
    filled = int(round(p * width / 100.0))
    return f"{'█' * filled}{'░' * (width - filled)}  {p}%"


class _LinuxOSD:
    """In-place replacing Freedesktop Notifications OSD (works over fullscreen Wayland/X11)."""

    def __init__(self) -> None:
        self._replace_id = 0
        self._dbus_iface: Any = None
        self._dbus_mod: Any = None
        self._dbus_failed = False
        self._has_notify_send = shutil.which("notify-send") is not None

    def _get_dbus_iface(self) -> Any:
        if self._dbus_iface is not None:
            return self._dbus_iface
        if self._dbus_failed:
            return None
        try:
            import dbus  # type: ignore

            bus = dbus.SessionBus()
            proxy = bus.get_object("org.freedesktop.Notifications", "/org/freedesktop/Notifications")
            self._dbus_mod = dbus
            self._dbus_iface = dbus.Interface(proxy, "org.freedesktop.Notifications")
            return self._dbus_iface
        except Exception:
            self._dbus_failed = True
            return None

    def show(self, title: str, body: str, icon: str, percent: Optional[int]) -> None:
        iface = self._get_dbus_iface()
        if iface is not None and self._dbus_mod is not None:
            dbus = self._dbus_mod
            hints: Dict[str, Any] = {
                "transient": dbus.Boolean(True),
                "urgency": dbus.Byte(1),
                "x-canonical-private-synchronous": dbus.String("trackdeck"),
            }
            if percent is not None:
                hints["value"] = dbus.Int32(max(0, min(100, int(percent))))
            try:
                nid = iface.Notify(
                    "TrackDeck",
                    dbus.UInt32(self._replace_id),
                    icon,
                    title,
                    body,
                    dbus.Array([], signature="s"),
                    dbus.Dictionary(hints, signature="sv"),
                    dbus.Int32(_EXPIRE_MS),
                )
                self._replace_id = int(nid)
                return
            except Exception:
                # Bus restarted or interface error: reset and try fallback once
                self._dbus_iface = None
                self._dbus_failed = True

        if not self._has_notify_send:
            return
        cmd = [
            "notify-send",
            "-a", "TrackDeck",
            "-e",
            "-t", str(_EXPIRE_MS),
            "-i", icon,
            "-h", "string:x-canonical-private-synchronous:trackdeck",
            "-p",
        ]
        if self._replace_id > 0:
            cmd.extend(["-r", str(self._replace_id)])
        if percent is not None:
            cmd.extend(["-h", f"int:value:{max(0, min(100, int(percent)))}"])
        cmd.extend([title, body])
        rc, out, _ = run_cmd(cmd, timeout=1.0)
        if rc == 0:
            txt = out.strip()
            if txt.isdigit():
                self._replace_id = int(txt)


class _MacOSOSD:
    """Lightweight macOS notification banner for discrete/settled TrackDeck events."""

    def show(self, title: str, body: str, icon: str, percent: Optional[int]) -> None:
        safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
        safe_body = body.replace("\\", "\\\\").replace('"', '\\"')
        script = f'display notification "{safe_body}" with title "{safe_title}"'
        run_cmd(["osascript", "-e", script], timeout=1.2)


class _WindowsOSD:
    """Topmost click-through Win32 HUD pill using ctypes (zero focus steal)."""

    def __init__(self) -> None:
        self._ready = False
        self._failed = False
        self._lock = threading.Lock()
        self._text = ""
        self._percent: Optional[int] = None
        self._hide_at = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _ensure_thread(self) -> bool:
        if self._failed:
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._thread = threading.Thread(target=self._loop, name="td-win-osd", daemon=True)
        self._thread.start()
        return True

    def show(self, title: str, body: str, icon: str, percent: Optional[int]) -> None:
        with self._lock:
            self._text = f"{title}  {body}".strip() if body else title
            self._percent = percent
            self._hide_at = time.monotonic() + (_EXPIRE_MS / 1000.0)
        self._ensure_thread()

    def _loop(self) -> None:
        try:
            import ctypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except Exception:
            self._failed = True
            return

        WS_POPUP = 0x80000000
        WS_EX_TOPMOST = 0x00000008
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_LAYERED = 0x00080000
        LWA_ALPHA = 0x00000002
        SW_SHOWNOACTIVATE = 4
        SW_HIDE = 0
        PM_REMOVE = 0x0001
        WM_PAINT = 0x000F
        WM_ERASEBKGND = 0x0014
        DT_CENTER = 0x0001
        DT_VCENTER = 0x0004
        DT_SINGLELINE = 0x0020
        TRANSPARENT_BK = 1
        SM_CXSCREEN = 0
        SM_CYSCREEN = 1

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_int32), ("top", ctypes.c_int32), ("right", ctypes.c_int32), ("bottom", ctypes.c_int32)]

        class PAINTSTRUCT(ctypes.Structure):
            _fields_ = [
                ("hdc", ctypes.c_void_p),
                ("fErase", ctypes.c_int32),
                ("rcPaint", RECT),
                ("fRestore", ctypes.c_int32),
                ("fIncUpdate", ctypes.c_int32),
                ("rgbReserved", ctypes.c_uint8 * 32),
            ]

        class MSG(ctypes.Structure):
            _fields_ = [
                ("hwnd", ctypes.c_void_p),
                ("message", ctypes.c_uint32),
                ("wParam", ctypes.c_size_t),
                ("lParam", ctypes.c_ssize_t),
                ("time", ctypes.c_uint32),
                ("pt_x", ctypes.c_int32),
                ("pt_y", ctypes.c_int32),
            ]

        wndproc_t = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t, ctypes.c_ssize_t)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint32),
                ("style", ctypes.c_uint32),
                ("lpfnWndProc", wndproc_t),
                ("cbClsExtra", ctypes.c_int32),
                ("cbWndExtra", ctypes.c_int32),
                ("hInstance", ctypes.c_void_p),
                ("hIcon", ctypes.c_void_p),
                ("hCursor", ctypes.c_void_p),
                ("hbrBackground", ctypes.c_void_p),
                ("lpszMenuName", ctypes.c_wchar_p),
                ("lpszClassName", ctypes.c_wchar_p),
                ("hIconSm", ctypes.c_void_p),
            ]

        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_ERASEBKGND:
                return 1
            if msg == WM_PAINT:
                ps = PAINTSTRUCT()
                hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
                with self._lock:
                    text = self._text
                    pct = self._percent
                rc = RECT(0, 0, 320, 68)
                bg = gdi32.CreateSolidBrush(0x001E1711)
                user32.FillRect(hdc, ctypes.byref(rc), bg)
                gdi32.DeleteObject(bg)
                if pct is not None:
                    bar_bg = gdi32.CreateSolidBrush(0x003D3127)
                    bar_rc = RECT(20, 48, 300, 56)
                    user32.FillRect(hdc, ctypes.byref(bar_rc), bar_bg)
                    gdi32.DeleteObject(bar_bg)
                    fill_w = int(280 * max(0, min(100, pct)) / 100)
                    fg = gdi32.CreateSolidBrush(0x00F8BD38)
                    fill_rc = RECT(20, 48, 20 + fill_w, 56)
                    user32.FillRect(hdc, ctypes.byref(fill_rc), fg)
                    gdi32.DeleteObject(fg)
                    text_rc = RECT(14, 10, 306, 42)
                else:
                    text_rc = RECT(14, 0, 306, 68)
                gdi32.SetBkMode(hdc, TRANSPARENT_BK)
                gdi32.SetTextColor(hdc, 0x00FCF6F3)
                user32.DrawTextW(hdc, text, -1, ctypes.byref(text_rc), DT_CENTER | DT_VCENTER | DT_SINGLELINE)
                user32.EndPaint(hwnd, ctypes.byref(ps))
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t, ctypes.c_ssize_t]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = ctypes.c_uint16
        user32.CreateWindowExW.argtypes = [
            ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
            ctypes.c_int32, ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        user32.CreateWindowExW.restype = ctypes.c_void_p
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int32]
        user32.InvalidateRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int32]
        user32.SetLayeredWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint8, ctypes.c_uint32]
        user32.BeginPaint.argtypes = [ctypes.c_void_p, ctypes.POINTER(PAINTSTRUCT)]
        user32.BeginPaint.restype = ctypes.c_void_p
        user32.EndPaint.argtypes = [ctypes.c_void_p, ctypes.POINTER(PAINTSTRUCT)]
        user32.FillRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(RECT), ctypes.c_void_p]
        user32.DrawTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int32, ctypes.POINTER(RECT), ctypes.c_uint32]
        user32.PeekMessageW.argtypes = [ctypes.POINTER(MSG), ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
        user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
        user32.DestroyWindow.argtypes = [ctypes.c_void_p]
        gdi32.CreateSolidBrush.argtypes = [ctypes.c_uint32]
        gdi32.CreateSolidBrush.restype = ctypes.c_void_p
        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi32.SetBkMode.argtypes = [ctypes.c_void_p, ctypes.c_int32]
        gdi32.SetTextColor.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        kernel32.GetModuleHandleW.restype = ctypes.c_void_p

        cb = wndproc_t(_wndproc)
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"TrackDeckOSD_{threading.get_ident()}"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = cb
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        user32.RegisterClassExW(ctypes.byref(wc))

        sw = user32.GetSystemMetrics(SM_CXSCREEN)
        sh = user32.GetSystemMetrics(SM_CYSCREEN)
        w, h = 320, 68
        x = (sw - w) // 2
        y = sh - 160
        ex_style = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_LAYERED
        hwnd = user32.CreateWindowExW(ex_style, cls_name, "TrackDeckOSD", WS_POPUP, x, y, w, h, None, None, hinst, None)
        if not hwnd:
            self._failed = True
            return
        user32.SetLayeredWindowAttributes(hwnd, 0, 232, LWA_ALPHA)

        visible = False
        last_key = None
        msg = MSG()
        try:
            while not self._stop.is_set():
                while user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, PM_REMOVE):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                now = time.monotonic()
                with self._lock:
                    should_show = now < self._hide_at
                    key = (self._text, self._percent)
                if should_show:
                    if not visible:
                        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
                        visible = True
                    if key != last_key:
                        last_key = key
                        user32.InvalidateRect(hwnd, None, 1)
                elif visible:
                    user32.ShowWindow(hwnd, SW_HIDE)
                    visible = False
                time.sleep(0.02)
        finally:
            user32.DestroyWindow(hwnd)

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


class _NullOSD:
    def show(self, title: str, body: str, icon: str, percent: Optional[int]) -> None:
        return

    def close(self) -> None:
        return


def _pick_icon(kind: str, percent: Optional[int], muted: bool = False) -> str:
    if kind == "brightness":
        return "display-brightness-symbolic"
    if kind == "volume":
        if muted or (percent is not None and percent <= 0):
            return "audio-volume-muted-symbolic"
        if percent is not None and percent < 35:
            return "audio-volume-low-symbolic"
        if percent is not None and percent < 70:
            return "audio-volume-medium-symbolic"
        return "audio-volume-high-symbolic"
    if kind == "mic":
        return "microphone-sensitivity-muted-symbolic" if muted else "microphone-sensitivity-high-symbolic"
    if kind == "play":
        return "media-playback-start-symbolic"
    if kind == "pause":
        return "media-playback-pause-symbolic"
    if kind == "next":
        return "media-skip-forward-symbolic"
    if kind == "previous":
        return "media-skip-backward-symbolic"
    if kind == "seek_fwd":
        return "media-seek-forward-symbolic"
    if kind == "seek_back":
        return "media-seek-backward-symbolic"
    return "preferences-desktop-display-symbolic"


class OSDManager:
    """Non-blocking coalescing OSD dispatcher (latest update always wins, zero queue lag)."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: Optional[Dict[str, Any]] = None
        self._stop = False
        self._last_sent = 0.0

        system = platform.system().lower()
        if system == "linux":
            self._backend: Any = _LinuxOSD()
        elif system == "darwin":
            self._backend = _MacOSOSD()
        elif system == "windows":
            self._backend = _WindowsOSD()
        else:
            self._backend = _NullOSD()

        self._worker = threading.Thread(target=self._run, name="td-osd", daemon=True)
        self._worker.start()

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.enabled = bool(enabled)

    def show_level(self, kind: str, title: str, percent: int, muted: bool = False) -> None:
        pct = max(0, min(100, int(percent)))
        body = "Muted" if muted else _ascii_bar(pct)
        self._enqueue(title=title, body=body, icon=_pick_icon(kind, pct, muted), percent=(0 if muted else pct))

    def show_event(self, kind: str, title: str, detail: str = "", muted: bool = False) -> None:
        self._enqueue(title=title, body=detail, icon=_pick_icon(kind, None, muted), percent=None)

    def _enqueue(self, title: str, body: str, icon: str, percent: Optional[int]) -> None:
        with self._cond:
            if not self.enabled or self._stop:
                return
            self._pending = {"title": title, "body": body, "icon": icon, "percent": percent}
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while self._pending is None and not self._stop:
                    self._cond.wait(timeout=0.5)
                if self._stop:
                    break
                wait = _MIN_INTERVAL_SEC - (time.monotonic() - self._last_sent)
                if wait > 0:
                    self._cond.wait(timeout=wait)
                    if self._stop:
                        break
                item = self._pending
                self._pending = None
                self._last_sent = time.monotonic()
            if item is None:
                continue
            try:
                self._backend.show(item["title"], item["body"], item["icon"], item["percent"])
            except Exception:
                pass

    def close(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        self._worker.join(timeout=1.0)
        close_fn = getattr(self._backend, "close", None)
        if close_fn is not None:
            close_fn()
