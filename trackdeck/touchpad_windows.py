"""Zero-dependency Windows Precision Touchpad Raw Input reader (WM_INPUT + hid.dll).

Works with Asus ExpertBook, Dell XPS, ThinkPad, Surface, and any Windows Precision
Touchpad using Usage Page 0x0D (Digitizers), Usage 0x05 (Touch Pad), without blocking
the cursor or requiring administrator privileges.
"""
from __future__ import annotations

import ctypes
import threading
import time
from typing import Any, Dict, Optional, Set, Tuple

from .gestures import TrackpadGestureEngine

_USAGE_PAGE_GENERIC_DESKTOP = 0x01
_USAGE_X = 0x30
_USAGE_Y = 0x31
_USAGE_PAGE_DIGITIZERS = 0x0D
_USAGE_TOUCHPAD = 0x05
_USAGE_TIP_SWITCH = 0x42
_USAGE_CONTACT_ID = 0x51
_USAGE_CONTACT_COUNT = 0x54

_RIDEV_INPUTSINK = 0x00000100
_RID_INPUT = 0x10000003
_RIDI_PREPARSEDDATA = 0x20000005
_RIM_TYPEHID = 2
_HIDP_INPUT = 0
_HIDP_STATUS_SUCCESS = 0x00110000
_WM_INPUT = 0x00FF
_WM_CLOSE = 0x0010
_HWND_MESSAGE = ctypes.c_void_p(-3)
_PM_REMOVE = 0x0001


class _HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", ctypes.c_uint16),
        ("UsagePage", ctypes.c_uint16),
        ("InputReportByteLength", ctypes.c_uint16),
        ("OutputReportByteLength", ctypes.c_uint16),
        ("FeatureReportByteLength", ctypes.c_uint16),
        ("Reserved", ctypes.c_uint16 * 17),
        ("NumberLinkCollectionNodes", ctypes.c_uint16),
        ("NumberInputButtonCaps", ctypes.c_uint16),
        ("NumberInputValueCaps", ctypes.c_uint16),
        ("NumberInputDataIndices", ctypes.c_uint16),
        ("NumberOutputButtonCaps", ctypes.c_uint16),
        ("NumberOutputValueCaps", ctypes.c_uint16),
        ("NumberOutputDataIndices", ctypes.c_uint16),
        ("NumberFeatureButtonCaps", ctypes.c_uint16),
        ("NumberFeatureValueCaps", ctypes.c_uint16),
        ("NumberFeatureDataIndices", ctypes.c_uint16),
    ]


class _HIDP_RANGE(ctypes.Structure):
    _fields_ = [
        ("UsageMin", ctypes.c_uint16),
        ("UsageMax", ctypes.c_uint16),
        ("StringMin", ctypes.c_uint16),
        ("StringMax", ctypes.c_uint16),
        ("DesignatorMin", ctypes.c_uint16),
        ("DesignatorMax", ctypes.c_uint16),
        ("DataIndexMin", ctypes.c_uint16),
        ("DataIndexMax", ctypes.c_uint16),
    ]


class _HIDP_NOT_RANGE(ctypes.Structure):
    _fields_ = [
        ("Usage", ctypes.c_uint16),
        ("Reserved1", ctypes.c_uint16),
        ("StringIndex", ctypes.c_uint16),
        ("Reserved2", ctypes.c_uint16),
        ("DesignatorIndex", ctypes.c_uint16),
        ("Reserved3", ctypes.c_uint16),
        ("DataIndex", ctypes.c_uint16),
        ("Reserved4", ctypes.c_uint16),
    ]


class _HIDP_U(ctypes.Union):
    _fields_ = [("Range", _HIDP_RANGE), ("NotRange", _HIDP_NOT_RANGE)]


class _HIDP_VALUE_CAPS(ctypes.Structure):
    _fields_ = [
        ("UsagePage", ctypes.c_uint16),
        ("ReportID", ctypes.c_uint8),
        ("IsAlias", ctypes.c_uint8),
        ("BitField", ctypes.c_uint16),
        ("LinkCollection", ctypes.c_uint16),
        ("LinkUsage", ctypes.c_uint16),
        ("LinkUsagePage", ctypes.c_uint16),
        ("IsRange", ctypes.c_uint8),
        ("IsStringRange", ctypes.c_uint8),
        ("IsDesignatorRange", ctypes.c_uint8),
        ("IsAbsolute", ctypes.c_uint8),
        ("HasNull", ctypes.c_uint8),
        ("Reserved", ctypes.c_uint8),
        ("BitSize", ctypes.c_uint16),
        ("ReportCount", ctypes.c_uint16),
        ("Reserved2", ctypes.c_uint16 * 5),
        ("UnitsExp", ctypes.c_uint32),
        ("Units", ctypes.c_uint32),
        ("LogicalMin", ctypes.c_int32),
        ("LogicalMax", ctypes.c_int32),
        ("PhysicalMin", ctypes.c_int32),
        ("PhysicalMax", ctypes.c_int32),
        ("u", _HIDP_U),
    ]


class _RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", ctypes.c_uint32),
        ("dwSize", ctypes.c_uint32),
        ("hDevice", ctypes.c_void_p),
        ("wParam", ctypes.c_size_t),
    ]


class _RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", ctypes.c_uint16),
        ("usUsage", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("hwndTarget", ctypes.c_void_p),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint32),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_uint32),
        ("pt_x", ctypes.c_int32),
        ("pt_y", ctypes.c_int32),
    ]


class _DeviceCache:
    """Cached HID preparsed data and per-contact LinkCollection ranges for one PTP device."""

    def __init__(self, preparsed: ctypes.Array, link_collections: list, bounds: Dict[Tuple[int, int], Tuple[int, int]]) -> None:
        self.preparsed = preparsed
        self.link_collections = link_collections
        self.bounds = bounds  # (link_collection, usage) -> (min, max)


class WindowsTouchpadMonitor:
    """Background daemon reading raw Windows Precision Touchpad contacts via WM_INPUT."""

    def __init__(self, engine: TrackpadGestureEngine) -> None:
        self._engine = engine
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._hwnd: int = 0
        self._devices: Dict[int, _DeviceCache] = {}
        self._active_ids: Set[int] = set()
        self._status: Dict[str, Any] = {
            "active": False,
            "status": "initializing",
            "device": "",
            "backend": "rawinput-ptp",
            "message": "",
        }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def _set_status(self, **kwargs: Any) -> None:
        with self._lock:
            self._status.update(kwargs)

    def start(self) -> Dict[str, Any]:
        self._thread = threading.Thread(target=self._run_loop, name="td-winptp", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)
        return self.status()

    def _run_loop(self) -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            hid = ctypes.WinDLL("hid", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except OSError as exc:
            self._set_status(active=False, status="unavailable", message=f"Win32 HID unavailable: {exc}")
            self._ready.set()
            return

        wndproc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t, ctypes.c_ssize_t)

        class _WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint32),
                ("style", ctypes.c_uint32),
                ("lpfnWndProc", wndproc_type),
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

        user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        user32.RegisterClassExW.restype = ctypes.c_uint16
        user32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
        user32.TranslateMessage.restype = ctypes.c_int32
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
        user32.DispatchMessageW.restype = ctypes.c_ssize_t
        user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t, ctypes.c_ssize_t]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.CreateWindowExW.argtypes = [
            ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
            ctypes.c_int32, ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        user32.CreateWindowExW.restype = ctypes.c_void_p
        user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(_RAWINPUTDEVICE), ctypes.c_uint32, ctypes.c_uint32]
        user32.RegisterRawInputDevices.restype = ctypes.c_int32
        user32.GetRawInputData.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32]
        user32.GetRawInputData.restype = ctypes.c_uint32
        user32.GetRawInputDeviceInfoW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        user32.GetRawInputDeviceInfoW.restype = ctypes.c_uint32
        user32.PeekMessageW.argtypes = [ctypes.POINTER(_MSG), ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
        user32.PeekMessageW.restype = ctypes.c_int32
        user32.DestroyWindow.argtypes = [ctypes.c_void_p]
        kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        kernel32.GetModuleHandleW.restype = ctypes.c_void_p

        hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(_HIDP_CAPS)]
        hid.HidP_GetCaps.restype = ctypes.c_int32
        hid.HidP_GetValueCaps.argtypes = [ctypes.c_int32, ctypes.POINTER(_HIDP_VALUE_CAPS), ctypes.POINTER(ctypes.c_uint16), ctypes.c_void_p]
        hid.HidP_GetValueCaps.restype = ctypes.c_int32
        hid.HidP_GetUsageValue.argtypes = [
            ctypes.c_int32, ctypes.c_uint16, ctypes.c_uint16, ctypes.c_uint16,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
        ]
        hid.HidP_GetUsageValue.restype = ctypes.c_int32
        hid.HidP_GetUsages.argtypes = [
            ctypes.c_int32, ctypes.c_uint16, ctypes.c_uint16, ctypes.POINTER(ctypes.c_uint16),
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
        ]
        hid.HidP_GetUsages.restype = ctypes.c_int32

        def _get_cache(hdev: int) -> Optional[_DeviceCache]:
            if hdev in self._devices:
                return self._devices[hdev]
            sz = ctypes.c_uint32(0)
            user32.GetRawInputDeviceInfoW(ctypes.c_void_p(hdev), _RIDI_PREPARSEDDATA, None, ctypes.byref(sz))
            if sz.value == 0:
                return None
            pp = (ctypes.c_uint8 * sz.value)()
            ret = user32.GetRawInputDeviceInfoW(ctypes.c_void_p(hdev), _RIDI_PREPARSEDDATA, pp, ctypes.byref(sz))
            if ret == 0 or ret == 0xFFFFFFFF:
                return None
            caps = _HIDP_CAPS()
            if hid.HidP_GetCaps(pp, ctypes.byref(caps)) != _HIDP_STATUS_SUCCESS:
                return None
            if caps.UsagePage != _USAGE_PAGE_DIGITIZERS or caps.Usage != _USAGE_TOUCHPAD:
                return None
            count = ctypes.c_uint16(caps.NumberInputValueCaps)
            if count.value == 0:
                return None
            vcaps = (_HIDP_VALUE_CAPS * count.value)()
            if hid.HidP_GetValueCaps(_HIDP_INPUT, vcaps, ctypes.byref(count), pp) != _HIDP_STATUS_SUCCESS:
                return None
            link_set = set()
            bounds: Dict[Tuple[int, int], Tuple[int, int]] = {}
            for i in range(count.value):
                vc = vcaps[i]
                if vc.IsRange:
                    continue
                usage = vc.u.NotRange.Usage
                if vc.UsagePage == _USAGE_PAGE_DIGITIZERS and usage == _USAGE_CONTACT_ID and vc.LinkCollection > 0:
                    link_set.add(int(vc.LinkCollection))
                if vc.UsagePage == _USAGE_PAGE_GENERIC_DESKTOP and usage in (_USAGE_X, _USAGE_Y):
                    bounds[(int(vc.LinkCollection), int(usage))] = (int(vc.LogicalMin), int(vc.LogicalMax))
            cache = _DeviceCache(pp, sorted(link_set), bounds)
            self._devices[hdev] = cache
            return cache

        def _handle_raw_input(lparam: int) -> None:
            size = ctypes.c_uint32(0)
            hdr_size = ctypes.sizeof(_RAWINPUTHEADER)
            user32.GetRawInputData(ctypes.c_void_p(lparam), _RID_INPUT, None, ctypes.byref(size), hdr_size)
            if size.value <= hdr_size:
                return
            buf = (ctypes.c_uint8 * size.value)()
            if user32.GetRawInputData(ctypes.c_void_p(lparam), _RID_INPUT, buf, ctypes.byref(size), hdr_size) != size.value:
                return
            hdr = _RAWINPUTHEADER.from_buffer_copy(buf)
            if hdr.dwType != _RIM_TYPEHID or not hdr.hDevice:
                return
            cache = _get_cache(int(hdr.hDevice))
            if cache is None:
                return
            # RAWHID starts right after RAWINPUTHEADER: dwSizeHid (u32), dwCount (u32), bRawData[]
            dw_size_hid = ctypes.c_uint32.from_buffer_copy(buf, hdr_size).value
            dw_count = ctypes.c_uint32.from_buffer_copy(buf, hdr_size + 4).value
            data_off = hdr_size + 8
            if dw_size_hid == 0 or dw_count == 0:
                return
            now = time.monotonic()
            for r_idx in range(dw_count):
                start = data_off + r_idx * dw_size_hid
                if start + dw_size_hid > size.value:
                    break
                report = (ctypes.c_uint8 * dw_size_hid).from_buffer(buf, start)
                seen: Set[int] = set()
                for lc in cache.link_collections:
                    cid_val = ctypes.c_uint32(0)
                    if hid.HidP_GetUsageValue(_HIDP_INPUT, _USAGE_PAGE_DIGITIZERS, lc, _USAGE_CONTACT_ID, ctypes.byref(cid_val), cache.preparsed, report, dw_size_hid) != _HIDP_STATUS_SUCCESS:
                        continue
                    x_val = ctypes.c_uint32(0)
                    y_val = ctypes.c_uint32(0)
                    if hid.HidP_GetUsageValue(_HIDP_INPUT, _USAGE_PAGE_GENERIC_DESKTOP, lc, _USAGE_X, ctypes.byref(x_val), cache.preparsed, report, dw_size_hid) != _HIDP_STATUS_SUCCESS:
                        continue
                    if hid.HidP_GetUsageValue(_HIDP_INPUT, _USAGE_PAGE_GENERIC_DESKTOP, lc, _USAGE_Y, ctypes.byref(y_val), cache.preparsed, report, dw_size_hid) != _HIDP_STATUS_SUCCESS:
                        continue
                    usages = (ctypes.c_uint16 * 8)()
                    ulen = ctypes.c_uint32(8)
                    tip_down = False
                    if hid.HidP_GetUsages(_HIDP_INPUT, _USAGE_PAGE_DIGITIZERS, lc, usages, ctypes.byref(ulen), cache.preparsed, report, dw_size_hid) == _HIDP_STATUS_SUCCESS:
                        for u_idx in range(ulen.value):
                            if usages[u_idx] == _USAGE_TIP_SWITCH:
                                tip_down = True
                                break
                    xmin, xmax = cache.bounds.get((lc, _USAGE_X), (0, 1))
                    ymin, ymax = cache.bounds.get((lc, _USAGE_Y), (0, 1))
                    nx = max(0.0, min(1.0, (x_val.value - xmin) / max(1, xmax - xmin)))
                    ny = max(0.0, min(1.0, (y_val.value - ymin) / max(1, ymax - ymin)))
                    cid = int(cid_val.value)
                    if tip_down:
                        seen.add(cid)
                        if cid not in self._active_ids:
                            self._active_ids.add(cid)
                            self._engine.finger_down(cid, nx, ny, ts=now)
                        else:
                            self._engine.finger_move(cid, nx, ny, ts=now)
                    elif cid in self._active_ids:
                        self._active_ids.discard(cid)
                        self._engine.finger_up(cid, ts=now)
                for gone in list(self._active_ids - seen):
                    self._active_ids.discard(gone)
                    self._engine.finger_up(gone, ts=now)
                self._engine.frame_end(ts=now)

        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == _WM_INPUT:
                _handle_raw_input(lparam)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        cb = wndproc_type(_wndproc)
        cls_name = f"TrackDeckPTP_{threading.get_ident()}"
        hinst = kernel32.GetModuleHandleW(None)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = cb
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        user32.RegisterClassExW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(0, cls_name, "TrackDeckPTP", 0, 0, 0, 0, 0, _HWND_MESSAGE, None, hinst, None)
        if not hwnd:
            self._set_status(active=False, status="error", message="Failed to create Raw Input message window")
            self._ready.set()
            return

        rid = _RAWINPUTDEVICE(_USAGE_PAGE_DIGITIZERS, _USAGE_TOUCHPAD, _RIDEV_INPUTSINK, hwnd)
        if not user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(_RAWINPUTDEVICE)):
            user32.DestroyWindow(hwnd)
            self._set_status(active=False, status="unavailable", message="Could not register Precision Touchpad Raw Input")
            self._ready.set()
            return

        self._hwnd = int(hwnd)
        self._set_status(active=True, status="active", device="Windows Precision Touchpad", message="")
        self._ready.set()

        msg = _MSG()
        try:
            while not self._stop.is_set():
                while user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, _PM_REMOVE):
                    if msg.message == _WM_CLOSE:
                        self._stop.set()
                        break
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                time.sleep(0.005)
        finally:
            user32.DestroyWindow(hwnd)
            self._hwnd = 0

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
