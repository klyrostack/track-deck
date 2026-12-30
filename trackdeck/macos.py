"""macOS backend (zero external Python dependencies).

Brightness: DisplayServices private framework via ctypes (Intel + Apple Silicon)
            -> `brightness` CLI (Homebrew) fallback
Audio/Mic:  osascript `get/set volume` (universal across built-in, USB, AirPods)
Media:      `nowplaying-cli` (optional) -> safe osascript for running Music/Spotify
            (never auto-launches closed apps)
"""
from __future__ import annotations

import ctypes
import re
import shutil
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from .controller import BaseController, clamp_int, empty_state, run_cmd

_OUT_VOL_RE = re.compile(r"output volume:\s*(\d+|missing value)", re.IGNORECASE)
_IN_VOL_RE = re.compile(r"input volume:\s*(\d+|missing value)", re.IGNORECASE)
_OUT_MUTE_RE = re.compile(r"output muted:\s*(true|false|missing value)", re.IGNORECASE)
_FIELD_SEP = "\x1e"


def parse_macos_volume_settings(output: str) -> Dict[str, Any]:
    """Parse `osascript -e 'get volume settings'` output safely."""
    out_vol: Optional[int] = None
    in_vol: Optional[int] = None
    out_muted = False

    m_out = _OUT_VOL_RE.search(output)
    if m_out and m_out.group(1).lower() != "missing value":
        out_vol = clamp_int(int(m_out.group(1)), 0, 100)

    m_in = _IN_VOL_RE.search(output)
    if m_in and m_in.group(1).lower() != "missing value":
        in_vol = clamp_int(int(m_in.group(1)), 0, 100)

    m_mute = _OUT_MUTE_RE.search(output)
    if m_mute and m_mute.group(1).lower() == "true":
        out_muted = True

    return {"output_volume": out_vol, "input_volume": in_vol, "output_muted": out_muted}


def parse_macos_media_output(output: str) -> Optional[Dict[str, str]]:
    """Parse tab/RS-separated media metadata from osascript."""
    raw = output.strip()
    if not raw or raw == "NONE":
        return None
    parts = raw.split(_FIELD_SEP)
    while len(parts) < 5:
        parts.append("")
    return {
        "player": parts[0].strip(),
        "status": parts[1].strip().lower() or "unknown",
        "title": parts[2].strip(),
        "artist": parts[3].strip(),
        "album": parts[4].strip(),
    }


class _DisplayServicesBrightness:
    """Thin ctypes wrapper for macOS DisplayServices brightness (Intel & Apple Silicon)."""

    def __init__(self) -> None:
        self._ok = False
        self._cg: Any = None
        self._ds: Any = None
        try:
            self._cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            self._ds = ctypes.CDLL(
                "/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices"
            )
            self._cg.CGMainDisplayID.restype = ctypes.c_uint32
            self._ds.DisplayServicesGetBrightness.argtypes = [
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_float),
            ]
            self._ds.DisplayServicesGetBrightness.restype = ctypes.c_int
            self._ds.DisplayServicesSetBrightness.argtypes = [ctypes.c_uint32, ctypes.c_float]
            self._ds.DisplayServicesSetBrightness.restype = ctypes.c_int
            self._ok = True
        except (OSError, AttributeError):
            self._ok = False

    def get(self) -> Optional[int]:
        if not self._ok:
            return None
        display_id = self._cg.CGMainDisplayID()
        val = ctypes.c_float(0.0)
        if self._ds.DisplayServicesGetBrightness(display_id, ctypes.byref(val)) != 0:
            return None
        return clamp_int(val.value * 100.0, 1, 100)

    def set(self, value: int) -> bool:
        if not self._ok:
            return False
        display_id = self._cg.CGMainDisplayID()
        norm = max(0.01, min(1.0, value / 100.0))
        return self._ds.DisplayServicesSetBrightness(display_id, ctypes.c_float(norm)) == 0


class MacOSController(BaseController):
    """Native macOS controller."""

    platform_name = "macos"

    def __init__(self, runner: Callable[..., Tuple[int, str, str]] = run_cmd) -> None:
        self._run = runner
        self._lock = threading.Lock()
        self._ds = _DisplayServicesBrightness() if runner is run_cmd else None
        self._has_brightness_cli = shutil.which("brightness") is not None
        self._has_nowplaying = shutil.which("nowplaying-cli") is not None
        self._last_mic_level = 65
        self._last_state = empty_state(self.platform_name)

    def _get_brightness_state(self) -> Dict[str, Any]:
        if self._ds is not None:
            val = self._ds.get()
            if val is not None:
                return {"available": True, "value": val, "min": 1, "max": 100, "backend": "displayservices", "message": ""}
        if self._has_brightness_cli:
            rc, out, _ = self._run(["brightness", "-l"], timeout=1.5)
            if rc == 0:
                m = re.search(r"brightness\s+([0-9]+(?:\.[0-9]+)?)", out)
                if m:
                    return {
                        "available": True,
                        "value": clamp_int(float(m.group(1)) * 100.0, 1, 100),
                        "min": 1,
                        "max": 100,
                        "backend": "brightness-cli",
                        "message": "",
                    }
        return {
            "available": False,
            "value": self._last_state["brightness"]["value"],
            "min": 1,
            "max": 100,
            "backend": "none",
            "message": "Built-in display brightness unavailable (external displays require DDC tool)",
        }

    def set_brightness(self, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 1, 100)
        if self._ds is not None and self._ds.set(val):
            state = {"available": True, "value": val, "min": 1, "max": 100, "backend": "displayservices", "message": ""}
            with self._lock:
                self._last_state["brightness"] = state
            return state
        if self._has_brightness_cli:
            rc, _, _ = self._run(["brightness", f"{val / 100.0:.2f}"], timeout=1.5)
            if rc == 0:
                state = {"available": True, "value": val, "min": 1, "max": 100, "backend": "brightness-cli", "message": ""}
                with self._lock:
                    self._last_state["brightness"] = state
                return state
        return {
            "available": False,
            "value": val,
            "min": 1,
            "max": 100,
            "backend": "none",
            "message": "Failed to set display brightness",
        }

    def _read_audio_settings(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        rc, out, _ = self._run(["osascript", "-e", "get volume settings"], timeout=1.5)
        if rc != 0:
            return (
                {"available": False, "value": self._last_state["volume"]["value"], "muted": False, "backend": "none", "message": "osascript unavailable"},
                {"available": False, "value": self._last_state["mic"]["value"], "muted": False, "backend": "none", "message": "osascript unavailable"},
            )
        parsed = parse_macos_volume_settings(out)
        if parsed["output_volume"] is not None:
            volume = {
                "available": True,
                "value": parsed["output_volume"],
                "muted": parsed["output_muted"],
                "backend": "osascript",
                "message": "",
            }
        else:
            volume = {
                "available": False,
                "value": self._last_state["volume"]["value"],
                "muted": False,
                "backend": "none",
                "message": "Output device does not support software volume control",
            }
        if parsed["input_volume"] is not None:
            in_val = parsed["input_volume"]
            with self._lock:
                if in_val > 0:
                    self._last_mic_level = in_val
            mic = {
                "available": True,
                "value": in_val,
                "muted": in_val == 0,
                "backend": "osascript",
                "message": "",
            }
        else:
            mic = {
                "available": False,
                "value": self._last_state["mic"]["value"],
                "muted": False,
                "backend": "none",
                "message": "No adjustable input microphone detected",
            }
        return volume, mic

    def set_volume(self, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 0, 100)
        rc, _, _ = self._run(["osascript", "-e", f"set volume output volume {val}"], timeout=1.5)
        if rc == 0:
            with self._lock:
                muted = bool(self._last_state["volume"]["muted"]) and val == 0
                state = {"available": True, "value": val, "muted": muted, "backend": "osascript", "message": ""}
                self._last_state["volume"] = state
            return state
        return {"available": False, "value": val, "muted": False, "backend": "none", "message": "Failed to set output volume"}

    def set_volume_mute(self, muted: Optional[bool] = None) -> Dict[str, Any]:
        if muted is None:
            cur_vol, _ = self._read_audio_settings()
            target = not cur_vol["muted"]
        else:
            target = bool(muted)
        flag = "true" if target else "false"
        rc, _, _ = self._run(["osascript", "-e", f"set volume output muted {flag}"], timeout=1.5)
        if rc == 0:
            vol, _ = self._read_audio_settings()
            with self._lock:
                self._last_state["volume"] = vol
            return vol
        return {"available": False, "value": self._last_state["volume"]["value"], "muted": target, "backend": "none", "message": "Failed to toggle output mute"}

    def set_mic(self, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 0, 100)
        rc, _, _ = self._run(["osascript", "-e", f"set volume input volume {val}"], timeout=1.5)
        if rc == 0:
            with self._lock:
                if val > 0:
                    self._last_mic_level = val
                state = {"available": True, "value": val, "muted": val == 0, "backend": "osascript", "message": ""}
                self._last_state["mic"] = state
            return state
        return {"available": False, "value": val, "muted": False, "backend": "none", "message": "Failed to set microphone volume"}

    def set_mic_mute(self, muted: Optional[bool] = None) -> Dict[str, Any]:
        _, cur_mic = self._read_audio_settings()
        target = (not cur_mic["muted"]) if muted is None else bool(muted)
        with self._lock:
            if cur_mic["available"] and cur_mic["value"] > 0:
                self._last_mic_level = cur_mic["value"]
            restore_val = self._last_mic_level if self._last_mic_level > 0 else 65
        new_val = 0 if target else restore_val
        rc, _, _ = self._run(["osascript", "-e", f"set volume input volume {new_val}"], timeout=1.5)
        if rc == 0:
            state = {"available": True, "value": new_val, "muted": target, "backend": "osascript", "message": ""}
            with self._lock:
                self._last_state["mic"] = state
            return state
        return {"available": False, "value": cur_mic["value"], "muted": cur_mic["muted"], "backend": "none", "message": "Failed to toggle mic mute"}

    def _get_media_state(self) -> Dict[str, Any]:
        if self._has_nowplaying:
            rc, out, _ = self._run(
                ["nowplaying-cli", "get", "playbackRate", "title", "artist", "album"],
                timeout=1.5,
            )
            if rc == 0 and out.strip():
                lines = [ln.strip() for ln in out.splitlines()]
                while len(lines) < 4:
                    lines.append("")
                rate = lines[0]
                status = "playing" if rate in ("1", "1.0") else ("paused" if rate in ("0", "0.0") else "unknown")
                if lines[1] != "null" and lines[1]:
                    return {
                        "available": True,
                        "status": status,
                        "title": lines[1],
                        "artist": "" if lines[2] == "null" else lines[2],
                        "album": "" if lines[3] == "null" else lines[3],
                        "player": "Now Playing",
                        "canSeek": False,
                        "backend": "nowplaying-cli",
                        "message": "",
                    }

        script = (
            'set sep to ASCII character 30\n'
            'if application "Spotify" is running then\n'
            '  tell application "Spotify"\n'
            '    set st to (player state as text)\n'
            '    if st is not "stopped" then\n'
            '      return "Spotify" & sep & st & sep & (name of current track) & sep & (artist of current track) & sep & (album of current track)\n'
            '    end if\n'
            '  end tell\n'
            'end if\n'
            'if application "Music" is running then\n'
            '  tell application "Music"\n'
            '    set st to (player state as text)\n'
            '    if st is not "stopped" then\n'
            '      return "Music" & sep & st & sep & (name of current track) & sep & (artist of current track) & sep & (album of current track)\n'
            '    end if\n'
            '  end tell\n'
            'end if\n'
            'return "NONE"'
        )
        rc, out, _ = self._run(["osascript", "-e", script], timeout=1.5)
        if rc == 0:
            parsed = parse_macos_media_output(out)
            if parsed:
                st = parsed["status"]
                if st not in ("playing", "paused", "stopped"):
                    st = "unknown"
                return {
                    "available": True,
                    "status": st,
                    "title": parsed["title"],
                    "artist": parsed["artist"],
                    "album": parsed["album"],
                    "player": parsed["player"],
                    "canSeek": True,
                    "backend": "osascript",
                    "message": "",
                }
        return {
            "available": False,
            "status": "unknown",
            "title": "",
            "artist": "",
            "album": "",
            "player": "",
            "canSeek": False,
            "backend": "none",
            "message": "Open Spotify or Apple Music (or install nowplaying-cli for all players)",
        }

    def media_action(self, action: str, offset_sec: float = 0.0) -> Dict[str, Any]:
        valid = {"play_pause", "next", "previous", "stop", "seek"}
        if action not in valid:
            raise ValueError(f"Unknown media action: {action!r}")

        if self._has_nowplaying and action in ("play_pause", "next", "previous"):
            np_map = {"play_pause": "togglePlayPause", "next": "next", "previous": "previous"}
            rc, _, _ = self._run(["nowplaying-cli", np_map[action]], timeout=1.5)
            if rc == 0:
                state = self._get_media_state()
                with self._lock:
                    self._last_state["media"] = state
                return state

        if action == "seek":
            delta = float(offset_sec)
            body = (
                f"set _t to (player position + ({delta:.2f}))\n"
                "    if _t < 0 then set _t to 0\n"
                "    set player position to _t"
            )
        else:
            cmd_map = {
                "play_pause": "playpause",
                "next": "next track",
                "previous": "previous track",
                "stop": "stop",
            }
            body = cmd_map[action]

        script = (
            'if application "Spotify" is running then\n'
            f'  tell application "Spotify" to {body}\n'
            '  return "OK"\n'
            'else if application "Music" is running then\n'
            f'  tell application "Music" to {body}\n'
            '  return "OK"\n'
            'end if\n'
            'return "NONE"'
        )
        self._run(["osascript", "-e", script], timeout=1.5)
        state = self._get_media_state()
        with self._lock:
            self._last_state["media"] = state
        return state

    def get_state(self) -> Dict[str, Any]:
        brightness = self._get_brightness_state()
        volume, mic = self._read_audio_settings()
        media = self._get_media_state()
        state = {
            "platform": self.platform_name,
            "timestamp": time.time(),
            "brightness": brightness,
            "volume": volume,
            "mic": mic,
            "media": media,
        }
        with self._lock:
            self._last_state = state
        return state
