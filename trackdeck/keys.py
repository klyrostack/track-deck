"""Zero-dependency Linux virtual keyboard helper for standalone YouTube Next/Prev.

Used ONLY as a fallback when a browser MPRIS player reports CanGoNext=false /
CanGoPrevious=false (e.g. a single YouTube video outside a playlist).
Tries /dev/uinput directly (works on Wayland & X11), then ydotool / xdotool.
"""
from __future__ import annotations

import fcntl
import os
import shutil
import struct
import threading
import time
from typing import Optional, Tuple

from .controller import run_cmd

_EV_SYN = 0x00
_EV_KEY = 0x01
_SYN_REPORT = 0

_KEY_P = 25
_KEY_LEFTSHIFT = 42
_KEY_N = 49
_BUS_USB = 0x03

_INPUT_EVENT_STRUCT = struct.Struct("llHHi")
_UINPUT_SETUP_STRUCT = struct.Struct("HHHH80sI")  # 92 bytes on Linux

_UI_BASE = ord("U")
_UI_DEV_CREATE = (_UI_BASE << 8) | 1
_UI_DEV_DESTROY = (_UI_BASE << 8) | 2
_UI_DEV_SETUP = (1 << 30) | (_UINPUT_SETUP_STRUCT.size << 16) | (_UI_BASE << 8) | 3
_UI_SET_EVBIT = (1 << 30) | (4 << 16) | (_UI_BASE << 8) | 100
_UI_SET_KEYBIT = (1 << 30) | (4 << 16) | (_UI_BASE << 8) | 101

_UINPUT_PATH = "/dev/uinput"
UINPUT_RULE_HINT = (
    "YouTube single video needs /dev/uinput access once: "
    "echo 'KERNEL==\"uinput\", GROUP=\"input\", MODE=\"0660\"' | "
    "sudo tee /etc/udev/rules.d/80-trackdeck-uinput.rules && sudo udevadm control --reload-rules && sudo udevadm trigger"
)


def _pack_ev(ev_type: int, code: int, value: int) -> bytes:
    return _INPUT_EVENT_STRUCT.pack(0, 0, ev_type, code, value)


class LinuxKeySender:
    """Thread-safe virtual key chord sender using /dev/uinput -> ydotool -> xdotool."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fd: Optional[int] = None
        self._uinput_failed = False
        self._has_ydotool = shutil.which("ydotool") is not None
        self._has_xdotool = shutil.which("xdotool") is not None

    def available(self) -> bool:
        return os.access(_UINPUT_PATH, os.W_OK) or self._has_ydotool or self._has_xdotool

    def _ensure_uinput(self) -> Optional[int]:
        if self._fd is not None:
            return self._fd
        if self._uinput_failed:
            return None
        if not os.access(_UINPUT_PATH, os.W_OK):
            return None
        try:
            fd = os.open(_UINPUT_PATH, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            self._uinput_failed = True
            return None
        try:
            fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_KEY)
            for key in (_KEY_LEFTSHIFT, _KEY_N, _KEY_P):
                fcntl.ioctl(fd, _UI_SET_KEYBIT, key)
            setup = _UINPUT_SETUP_STRUCT.pack(_BUS_USB, 0x1209, 0x5444, 1, b"TrackDeck Keys", 0)
            fcntl.ioctl(fd, _UI_DEV_SETUP, setup)
            fcntl.ioctl(fd, _UI_DEV_CREATE)
            time.sleep(0.06)  # allow compositor/libinput to attach the virtual keyboard
            self._fd = fd
            return fd
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
            self._uinput_failed = True
            return None

    def _send_shift_key(self, key_code: int, xdo_key: str) -> Tuple[bool, str]:
        with self._lock:
            fd = self._ensure_uinput()
            if fd is not None:
                try:
                    seq = (
                        _pack_ev(_EV_KEY, _KEY_LEFTSHIFT, 1)
                        + _pack_ev(_EV_SYN, _SYN_REPORT, 0)
                        + _pack_ev(_EV_KEY, key_code, 1)
                        + _pack_ev(_EV_SYN, _SYN_REPORT, 0)
                        + _pack_ev(_EV_KEY, key_code, 0)
                        + _pack_ev(_EV_SYN, _SYN_REPORT, 0)
                        + _pack_ev(_EV_KEY, _KEY_LEFTSHIFT, 0)
                        + _pack_ev(_EV_SYN, _SYN_REPORT, 0)
                    )
                    os.write(fd, seq)
                    return True, ""
                except OSError as exc:
                    self._close_locked()
                    return False, str(exc)

        if self._has_ydotool:
            rc, _, _ = run_cmd(
                ["ydotool", "key", f"{_KEY_LEFTSHIFT}:1", f"{key_code}:1", f"{key_code}:0", f"{_KEY_LEFTSHIFT}:0"],
                timeout=1.0,
            )
            if rc == 0:
                return True, ""

        if self._has_xdotool and os.environ.get("DISPLAY"):
            rc, _, _ = run_cmd(["xdotool", "key", "--clearmodifiers", f"shift+{xdo_key}"], timeout=1.0)
            if rc == 0:
                return True, ""

        return False, "No next/prev track (enable /dev/uinput once for YouTube Shift+N/P)"

    def send_youtube_next(self) -> Tuple[bool, str]:
        return self._send_shift_key(_KEY_N, "n")

    def send_youtube_previous(self) -> Tuple[bool, str]:
        return self._send_shift_key(_KEY_P, "p")

    def _close_locked(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                fcntl.ioctl(fd, _UI_DEV_DESTROY)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()
