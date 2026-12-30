"""Zero-dependency macOS MultitouchSupport.framework physical trackpad reader.

Reads normalized (x, y) finger contacts directly from the MacBook trackpad
or Magic Trackpad. Requires Input Monitoring / Accessibility permission for Terminal.
"""
from __future__ import annotations

import ctypes
import threading
import time
from typing import Any, Dict, Optional

from .gestures import TrackpadGestureEngine

# 64-bit macOS MultitouchSupport.framework structs (total MTTouch size = 96 bytes)
_MT_STATE_MAKING = 3
_MT_STATE_TOUCHING = 4
_MT_STATE_BREAKING = 5


class _MTPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_float), ("y", ctypes.c_float)]


class _MTVector(ctypes.Structure):
    _fields_ = [("pos", _MTPoint), ("vel", _MTPoint)]


class MTTouch(ctypes.Structure):
    _fields_ = [
        ("frame", ctypes.c_int32),
        ("_pad0", ctypes.c_int32),
        ("timestamp", ctypes.c_double),
        ("identifier", ctypes.c_int32),
        ("state", ctypes.c_int32),
        ("fingerID", ctypes.c_int32),
        ("handID", ctypes.c_int32),
        ("normalized", _MTVector),
        ("size", ctypes.c_float),
        ("zero1", ctypes.c_int32),
        ("angle", ctypes.c_float),
        ("majorAxis", ctypes.c_float),
        ("minorAxis", ctypes.c_float),
        ("_pad1", ctypes.c_int32),
        ("absolute", _MTVector),
        ("unk", ctypes.c_int32),
        ("zDensity", ctypes.c_float),
    ]


_MT_CALLBACK = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.POINTER(MTTouch),
    ctypes.c_int,
    ctypes.c_double,
    ctypes.c_int,
)


class MacOSTouchpadMonitor:
    """Reads live macOS trackpad contacts via MultitouchSupport.framework."""

    def __init__(self, engine: TrackpadGestureEngine) -> None:
        self._engine = engine
        self._lock = threading.Lock()
        self._lib: Any = None
        self._device: Any = None
        self._callback: Any = None  # keep strong reference to prevent GC crash
        self._active_ids = set()
        self._status: Dict[str, Any] = {
            "active": False,
            "status": "initializing",
            "device": "",
            "backend": "multitouch-framework",
            "message": "",
        }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def _set_status(self, **kwargs: Any) -> None:
        with self._lock:
            self._status.update(kwargs)

    def start(self) -> Dict[str, Any]:
        try:
            lib = ctypes.CDLL(
                "/System/Library/PrivateFrameworks/MultitouchSupport.framework/MultitouchSupport"
            )
            lib.MTDeviceCreateDefault.restype = ctypes.c_void_p
            lib.MTRegisterContactFrameCallback.argtypes = [ctypes.c_void_p, _MT_CALLBACK]
            lib.MTUnregisterContactFrameCallback.argtypes = [ctypes.c_void_p, _MT_CALLBACK]
            lib.MTDeviceStart.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.MTDeviceStop.argtypes = [ctypes.c_void_p]
        except (OSError, AttributeError) as exc:
            self._set_status(active=False, status="unavailable", message=f"MultitouchSupport unavailable: {exc}")
            return self.status()

        dev = lib.MTDeviceCreateDefault()
        if not dev:
            self._set_status(
                active=False,
                status="permission_denied",
                message="No trackpad accessible (grant Input Monitoring permission in System Settings)",
            )
            return self.status()

        def _cb(_dev, ptr, count, _ts, _frame):
            now = time.monotonic()
            seen = set()
            for i in range(max(0, count)):
                t = ptr[i]
                cid = int(t.identifier)
                # Apple reports y=0 at bottom, y=1 at top -> flip so y=0 is top edge
                x = float(t.normalized.pos.x)
                y = 1.0 - float(t.normalized.pos.y)
                if t.state in (_MT_STATE_MAKING, _MT_STATE_TOUCHING):
                    seen.add(cid)
                    if cid not in self._active_ids:
                        self._active_ids.add(cid)
                        self._engine.finger_down(cid, x, y, ts=now)
                    else:
                        self._engine.finger_move(cid, x, y, ts=now)
                elif t.state >= _MT_STATE_BREAKING and cid in self._active_ids:
                    self._active_ids.discard(cid)
                    self._engine.finger_up(cid, ts=now)
            for gone in list(self._active_ids - seen):
                self._active_ids.discard(gone)
                self._engine.finger_up(gone, ts=now)
            self._engine.frame_end(ts=now)
            return 0

        self._lib = lib
        self._device = dev
        self._callback = _MT_CALLBACK(_cb)
        lib.MTRegisterContactFrameCallback(dev, self._callback)
        lib.MTDeviceStart(dev, 0)
        self._set_status(active=True, status="active", device="Apple Multitouch Trackpad", message="")
        return self.status()

    def close(self) -> None:
        if self._lib is not None and self._device is not None:
            try:
                if self._callback is not None:
                    self._lib.MTUnregisterContactFrameCallback(self._device, self._callback)
                self._lib.MTDeviceStop(self._device)
            except (OSError, AttributeError):
                pass
            time.sleep(0.05)  # allow any in-flight framework callback to unwind safely
            self._device = None
