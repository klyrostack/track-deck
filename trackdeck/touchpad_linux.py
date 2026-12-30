"""Zero-dependency Linux evdev multitouch trackpad reader (X11 + Wayland).

Reads raw ABS_MT_* coordinates from /dev/input/eventX in non-grabbing mode so
normal cursor movement and 2/3-finger gestures can never be locked out.
"""
from __future__ import annotations

import fcntl
import os
import select
import struct
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .gestures import TrackpadGestureEngine

_EV_SYN = 0x00
_EV_KEY = 0x01
_EV_ABS = 0x03
_SYN_REPORT = 0x00
_BTN_LEFT = 0x110

_ABS_MT_SLOT = 0x2F
_ABS_MT_POSITION_X = 0x35
_ABS_MT_POSITION_Y = 0x36
_ABS_MT_TRACKING_ID = 0x39

_INPUT_PROP_POINTER = 0x00
_INPUT_PROP_DIRECT = 0x01

_INPUT_EVENT_STRUCT = struct.Struct("llHHi")
_ABSINFO_STRUCT = struct.Struct("iiiiii")

_TOUCHPAD_HINTS = ("touchpad", "trackpad", "asuf", "asue", "elan", "synaptics", "bcm5974", "magic trackpad")
_REJECT_HINTS = ("touchscreen", "stylus", "pen", "tablet", "wacom", "digitizer")


def _ioc_read(nr: int, size: int) -> int:
    return (2 << 30) | (size << 16) | (ord("E") << 8) | nr


def _eviocgabs(axis: int) -> int:
    return _ioc_read(0x40 + axis, _ABSINFO_STRUCT.size)


def _eviocgbit(ev_type: int, length: int) -> int:
    return _ioc_read(0x20 + ev_type, length)


def _bit_is_set(buf: bytes, bit: int) -> bool:
    idx = bit // 8
    return idx < len(buf) and bool(buf[idx] & (1 << (bit % 8)))


def _parse_hex_bitmap(text: str) -> int:
    """Parse Linux sysfs hex bitmap (space-separated machine words, MSB word first)."""
    val = 0
    word_bits = struct.calcsize("L") * 8
    for part in text.strip().split():
        try:
            word = int(part, 16)
        except ValueError:
            return 0
        val = (val << word_bits) | word
    return val


def find_linux_touchpad() -> Optional[Tuple[str, str]]:
    """Scan /sys/class/input/event* and return (device_path, friendly_name) for laptop touchpad."""
    root = Path("/sys/class/input")
    if not root.is_dir():
        return None
    candidates = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.name.startswith("event"):
            continue
        dev_dir = entry / "device"
        name_path = dev_dir / "name"
        if not name_path.is_file():
            continue
        try:
            name = name_path.read_text(encoding="utf-8", errors="replace").strip()
            ev_caps = _parse_hex_bitmap((dev_dir / "capabilities" / "ev").read_text(encoding="utf-8"))
            abs_caps = _parse_hex_bitmap((dev_dir / "capabilities" / "abs").read_text(encoding="utf-8"))
            prop_path = dev_dir / "properties"
            props = _parse_hex_bitmap(prop_path.read_text(encoding="utf-8")) if prop_path.is_file() else 0
        except OSError:
            continue

        if not (ev_caps & (1 << _EV_ABS)):
            continue
        if not ((abs_caps & (1 << _ABS_MT_POSITION_X)) and (abs_caps & (1 << _ABS_MT_POSITION_Y))):
            continue

        low = name.lower()
        if any(bad in low for bad in _REJECT_HINTS):
            continue
        is_direct = bool(props & (1 << _INPUT_PROP_DIRECT))
        is_pointer = bool(props & (1 << _INPUT_PROP_POINTER))
        if is_direct and not is_pointer:
            continue

        score = 0
        if "touchpad" in low or "trackpad" in low:
            score += 10
        if any(h in low for h in _TOUCHPAD_HINTS):
            score += 5
        if is_pointer:
            score += 3
        candidates.append((score, f"/dev/input/{entry.name}", name))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1]))
    _, path, name = candidates[0]
    return path, name


class EvdevMTDecoder:
    """Decodes Linux Type-B multitouch input_event structs into TrackpadGestureEngine calls."""

    def __init__(
        self,
        engine: TrackpadGestureEngine,
        min_x: int,
        max_x: int,
        min_y: int,
        max_y: int,
    ) -> None:
        self._engine = engine
        self._min_x = min_x
        self._span_x = max(1, max_x - min_x)
        self._min_y = min_y
        self._span_y = max(1, max_y - min_y)
        self._slot = 0
        self._slots: Dict[int, Dict[str, Any]] = {}

    def _norm_x(self, raw: int) -> float:
        return max(0.0, min(1.0, (raw - self._min_x) / self._span_x))

    def _norm_y(self, raw: int) -> float:
        return max(0.0, min(1.0, (raw - self._min_y) / self._span_y))

    def _slot_state(self, slot: int) -> Dict[str, Any]:
        st = self._slots.get(slot)
        if st is None:
            st = {
                "active": False,
                "tid": -1,
                "x": 0.5,
                "y": 0.5,
                "pending_down": False,
                "pending_up": False,
                "pending_move": False,
                "replaced_tid": None,
            }
            self._slots[slot] = st
        return st

    def feed_event(self, ev_type: int, code: int, value: int, ts: Optional[float] = None) -> None:
        if ev_type == _EV_ABS:
            if code == _ABS_MT_SLOT:
                self._slot = value
                return
            st = self._slot_state(self._slot)
            if code == _ABS_MT_TRACKING_ID:
                if value == -1:
                    if st["active"]:
                        st["pending_up"] = True
                else:
                    if st["active"] and st["tid"] != value:
                        st["replaced_tid"] = st["tid"]
                    st["tid"] = value
                    st["active"] = True
                    st["pending_down"] = True
            elif code == _ABS_MT_POSITION_X:
                st["x"] = self._norm_x(value)
                st["pending_move"] = True
            elif code == _ABS_MT_POSITION_Y:
                st["y"] = self._norm_y(value)
                st["pending_move"] = True
        elif ev_type == _EV_KEY and code == _BTN_LEFT and value == 1:
            self._engine.button_press(ts=ts)
        elif ev_type == _EV_SYN and code == _SYN_REPORT:
            now = time.monotonic() if ts is None else ts
            for st in self._slots.values():
                if st["replaced_tid"] is not None:
                    self._engine.finger_up(st["replaced_tid"], ts=now)
                    st["replaced_tid"] = None
                if st["pending_up"]:
                    self._engine.finger_up(st["tid"], ts=now)
                    st["active"] = False
                    st["tid"] = -1
                    st["pending_up"] = False
                    st["pending_down"] = False
                    st["pending_move"] = False
                elif st["pending_down"]:
                    self._engine.finger_down(st["tid"], st["x"], st["y"], ts=now)
                    st["pending_down"] = False
                    st["pending_move"] = False
                elif st["pending_move"] and st["active"]:
                    self._engine.finger_move(st["tid"], st["x"], st["y"], ts=now)
                    st["pending_move"] = False
            self._engine.frame_end(ts=now)

    def feed_bytes(self, data: bytes, ts: Optional[float] = None) -> None:
        sz = _INPUT_EVENT_STRUCT.size
        usable = len(data) - (len(data) % sz)
        for off in range(0, usable, sz):
            _, _, ev_type, code, value = _INPUT_EVENT_STRUCT.unpack_from(data, off)
            self.feed_event(ev_type, code, value, ts=ts)


class LinuxTouchpadMonitor:
    """Background daemon reading raw laptop touchpad contacts via Linux evdev."""

    def __init__(self, engine: TrackpadGestureEngine) -> None:
        self._engine = engine
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._status: Dict[str, Any] = {
            "active": False,
            "status": "initializing",
            "device": "",
            "backend": "evdev",
            "message": "",
        }
        self._lock = threading.Lock()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def _set_status(self, **kwargs: Any) -> None:
        with self._lock:
            self._status.update(kwargs)

    def start(self) -> Dict[str, Any]:
        found = find_linux_touchpad()
        if found is None:
            self._set_status(
                active=False,
                status="unavailable",
                device="",
                message="No multitouch laptop touchpad detected in /sys/class/input",
            )
            return self.status()

        dev_path, dev_name = found
        try:
            fd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError:
            self._set_status(
                active=False,
                status="permission_denied",
                device=f"{dev_name} ({dev_path})",
                message="Run once: sudo usermod -aG input $USER && log out/in (then relaunch TrackDeck)",
            )
            return self.status()
        except OSError as exc:
            self._set_status(
                active=False,
                status="error",
                device=f"{dev_name} ({dev_path})",
                message=str(exc),
            )
            return self.status()

        try:
            buf_x = bytearray(_ABSINFO_STRUCT.size)
            buf_y = bytearray(_ABSINFO_STRUCT.size)
            fcntl.ioctl(fd, _eviocgabs(_ABS_MT_POSITION_X), buf_x, True)
            fcntl.ioctl(fd, _eviocgabs(_ABS_MT_POSITION_Y), buf_y, True)
            _, min_x, max_x, _, _, _ = _ABSINFO_STRUCT.unpack(buf_x)
            _, min_y, max_y, _, _, _ = _ABSINFO_STRUCT.unpack(buf_y)
        except OSError as exc:
            os.close(fd)
            self._set_status(
                active=False,
                status="error",
                device=f"{dev_name} ({dev_path})",
                message=f"Could not read touchpad axis bounds: {exc}",
            )
            return self.status()

        decoder = EvdevMTDecoder(self._engine, min_x, max_x, min_y, max_y)
        self._set_status(
            active=True,
            status="active",
            device=f"{dev_name} ({dev_path})",
            message="",
        )
        self._thread = threading.Thread(target=self._loop, args=(fd, decoder), name="td-evdev", daemon=True)
        self._thread.start()
        return self.status()

    def _loop(self, fd: int, decoder: EvdevMTDecoder) -> None:
        chunk_size = _INPUT_EVENT_STRUCT.size * 64
        try:
            while not self._stop.is_set():
                try:
                    ready, _, _ = select.select([fd], [], [], 0.25)
                except (OSError, ValueError):
                    break
                if not ready:
                    continue
                try:
                    data = os.read(fd, chunk_size)
                except BlockingIOError:
                    continue
                except OSError as exc:
                    self._set_status(active=False, status="disconnected", message=str(exc))
                    break
                if not data:
                    self._set_status(active=False, status="disconnected", message="Touchpad disconnected")
                    break
                decoder.feed_bytes(data)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
