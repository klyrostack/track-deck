"""Linux OS backend (zero external Python dependencies).

Brightness: sysfs direct -> brightnessctl -> GNOME SettingsDaemon -> KDE PowerDevil
            -> systemd-logind -> light -> xbacklight
Audio/Mic:  wpctl (PipeWire) -> pactl (PulseAudio) -> amixer (ALSA)
Media:      playerctl -> MPRIS over D-Bus via busctl JSON -> gdbus
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .controller import BaseController, clamp_int, empty_state, run_cmd
from .keys import LinuxKeySender

_BROWSER_MPRIS_HINTS = (
    "chrome", "chromium", "firefox", "brave", "edge",
    "vivaldi", "opera", "zen", "librewolf", "floorp", "waterfox",
)

_BACKLIGHT_ROOT = Path("/sys/class/backlight")
_PREFERRED_BACKLIGHTS = ("intel_backlight", "amdgpu_bl", "nvidia_", "apple-panel", "acpi_video")
_WPCTL_VOL_RE = re.compile(r"Volume:\s*([0-9]+(?:\.[0-9]+)?)")
_PCT_RE = re.compile(r"(\d+)\s*%")
_AMIXER_SWITCH_RE = re.compile(r"\[(on|off)\]")
_GDBUS_STR_RE = re.compile(r"['\"]([^'\"]*)['\"]")
_GDBUS_INT_RE = re.compile(r"(-?\d+)")


def _c_locale_env() -> Dict[str, str]:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


def parse_wpctl_volume(output: str) -> Optional[Tuple[int, bool]]:
    """Parse `wpctl get-volume` output into (percent_0_100, muted)."""
    match = _WPCTL_VOL_RE.search(output)
    if not match:
        return None
    percent = clamp_int(float(match.group(1)) * 100.0, 0, 100)
    muted = "[MUTED]" in output.upper()
    return percent, muted


def parse_pactl_percent(output: str) -> Optional[int]:
    """Parse `pactl get-sink-volume` / `get-source-volume` output into percent."""
    values = [int(m) for m in _PCT_RE.findall(output)]
    if not values:
        return None
    return clamp_int(sum(values) / len(values), 0, 100)


def parse_amixer_state(output: str) -> Optional[Tuple[int, bool]]:
    """Parse `amixer -M sget` output into (percent_0_100, muted)."""
    pct_values = [int(m) for m in _PCT_RE.findall(output)]
    if not pct_values:
        return None
    percent = clamp_int(sum(pct_values) / len(pct_values), 0, 100)
    switches = _AMIXER_SWITCH_RE.findall(output)
    muted = bool(switches) and all(s == "off" for s in switches)
    return percent, muted


def parse_brightnessctl_machine(output: str) -> Optional[int]:
    """Parse `brightnessctl -m` CSV line (dev,class,cur,pct%,max) into percent."""
    for line in output.splitlines():
        parts = line.strip().split(",")
        if len(parts) >= 5:
            pct = _PCT_RE.search(parts[3])
            if pct:
                return clamp_int(int(pct.group(1)), 1, 100)
            try:
                cur = float(parts[2])
                max_v = float(parts[4])
                if max_v > 0:
                    return clamp_int(cur * 100.0 / max_v, 1, 100)
            except ValueError:
                continue
    return None


def parse_busctl_mpris_players(json_output: str) -> List[str]:
    """Extract `org.mpris.MediaPlayer2.*` service names from `busctl --json=short list`."""
    try:
        items = json.loads(json_output)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(items, list):
        return []
    names: List[str] = []
    for item in items:
        if isinstance(item, dict):
            name = item.get("name", "")
            if isinstance(name, str) and name.startswith("org.mpris.MediaPlayer2."):
                names.append(name)
    return names


def parse_busctl_metadata(json_output: str) -> Dict[str, Any]:
    """Extract title, artist, album from `busctl --json=short get-property ... Metadata`."""
    result = {"title": "", "artist": "", "album": ""}
    try:
        payload = json.loads(json_output)
    except (json.JSONDecodeError, TypeError):
        return result
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return result

    title_entry = data.get("xesam:title")
    if isinstance(title_entry, dict) and isinstance(title_entry.get("data"), str):
        result["title"] = title_entry["data"]

    artist_entry = data.get("xesam:artist")
    if isinstance(artist_entry, dict):
        artist_data = artist_entry.get("data")
        if isinstance(artist_data, list):
            result["artist"] = ", ".join(str(a) for a in artist_data if a)
        elif isinstance(artist_data, str):
            result["artist"] = artist_data

    album_entry = data.get("xesam:album")
    if isinstance(album_entry, dict) and isinstance(album_entry.get("data"), str):
        result["album"] = album_entry["data"]
    return result


class LinuxController(BaseController):
    """Native Linux controller using standard system utilities and sysfs/D-Bus."""

    platform_name = "linux"

    def __init__(self, runner: Callable[..., Tuple[int, str, str]] = run_cmd) -> None:
        self._run = runner
        self._env = _c_locale_env()
        self._lock = threading.Lock()
        self._backlight_dir: Optional[Path] = self._find_backlight_dir()
        self._brightness_backend: Optional[str] = None
        self._audio_backend: Optional[str] = None
        self._mic_backend: Optional[str] = None
        self._alsa_sink_ctrl: str = "Master"
        self._alsa_mic_ctrl: str = "Capture"
        self._last_state: Dict[str, Any] = empty_state(self.platform_name)

        self._has_brightnessctl = shutil.which("brightnessctl") is not None
        self._has_busctl = shutil.which("busctl") is not None
        self._has_gdbus = shutil.which("gdbus") is not None
        self._has_light = shutil.which("light") is not None
        self._has_xbacklight = shutil.which("xbacklight") is not None
        self._has_wpctl = shutil.which("wpctl") is not None
        self._has_pactl = shutil.which("pactl") is not None
        self._has_amixer = shutil.which("amixer") is not None
        self._has_playerctl = shutil.which("playerctl") is not None
        self._use_pydbus = runner is run_cmd
        self._dbus_lock = threading.Lock()
        self._dbus_mod: Any = None
        self._dbus_bus: Any = None
        self._dbus_unavailable = False
        self._keys = LinuxKeySender()

    def _find_backlight_dir(self) -> Optional[Path]:
        if not _BACKLIGHT_ROOT.is_dir():
            return None
        try:
            entries = sorted(
                (p for p in _BACKLIGHT_ROOT.iterdir() if (p / "brightness").is_file() and (p / "max_brightness").is_file()),
                key=lambda p: p.name,
            )
        except OSError:
            return None
        if not entries:
            return None
        for prefix in _PREFERRED_BACKLIGHTS:
            for entry in entries:
                if entry.name.startswith(prefix):
                    return entry
        return entries[0]

    # ---------- Brightness ----------

    def _read_sysfs_brightness(self) -> Optional[int]:
        bl = self._backlight_dir
        if bl is None:
            return None
        try:
            cur = int((bl / "brightness").read_text(encoding="utf-8").strip())
            max_v = int((bl / "max_brightness").read_text(encoding="utf-8").strip())
            if max_v <= 0:
                return None
            return clamp_int(cur * 100.0 / max_v, 1, 100)
        except (OSError, ValueError):
            return None

    def _write_sysfs_brightness(self, value: int) -> bool:
        bl = self._backlight_dir
        if bl is None:
            return False
        target = bl / "brightness"
        if not os.access(target, os.W_OK):
            return False
        try:
            max_v = int((bl / "max_brightness").read_text(encoding="utf-8").strip())
            raw = max(1, min(max_v, int(round(max_v * value / 100.0))))
            target.write_text(f"{raw}\n", encoding="utf-8")
            return True
        except (OSError, ValueError):
            return False

    def _gnome_get_brightness(self) -> Optional[int]:
        if self._has_busctl:
            rc, out, _ = self._run(
                [
                    "busctl", "--user", "--json=short", "get-property",
                    "org.gnome.SettingsDaemon.Power",
                    "/org/gnome/SettingsDaemon/Power",
                    "org.gnome.SettingsDaemon.Power.Screen",
                    "Brightness",
                ],
                timeout=1.5,
                env=self._env,
            )
            if rc == 0:
                try:
                    val = json.loads(out).get("data")
                    if isinstance(val, (int, float)) and val >= 0:
                        return clamp_int(val, 1, 100)
                except (json.JSONDecodeError, AttributeError, ValueError):
                    pass
        if self._has_gdbus:
            rc, out, _ = self._run(
                [
                    "gdbus", "call", "--session",
                    "--dest", "org.gnome.SettingsDaemon.Power",
                    "--object-path", "/org/gnome/SettingsDaemon/Power",
                    "--method", "org.freedesktop.DBus.Properties.Get",
                    "org.gnome.SettingsDaemon.Power.Screen",
                    "Brightness",
                ],
                timeout=1.5,
                env=self._env,
            )
            if rc == 0:
                m = _GDBUS_INT_RE.search(out)
                if m and int(m.group(1)) >= 0:
                    return clamp_int(int(m.group(1)), 1, 100)
        return None

    def _gnome_set_brightness(self, value: int) -> bool:
        if self._has_busctl:
            rc, _, _ = self._run(
                [
                    "busctl", "--user", "set-property",
                    "org.gnome.SettingsDaemon.Power",
                    "/org/gnome/SettingsDaemon/Power",
                    "org.gnome.SettingsDaemon.Power.Screen",
                    "Brightness", "i", str(value),
                ],
                timeout=1.5,
                env=self._env,
            )
            if rc == 0:
                return True
        if self._has_gdbus:
            rc, _, _ = self._run(
                [
                    "gdbus", "call", "--session",
                    "--dest", "org.gnome.SettingsDaemon.Power",
                    "--object-path", "/org/gnome/SettingsDaemon/Power",
                    "--method", "org.freedesktop.DBus.Properties.Set",
                    "org.gnome.SettingsDaemon.Power.Screen",
                    "Brightness", f"<int32 {value}>",
                ],
                timeout=1.5,
                env=self._env,
            )
            if rc == 0:
                return True
        return False

    def _kde_brightness_max(self) -> Optional[int]:
        if not self._has_busctl:
            return None
        rc, out, _ = self._run(
            [
                "busctl", "--user", "--json=short", "call",
                "org.kde.Solid.PowerManagement",
                "/org/kde/Solid/PowerManagement/Actions/BrightnessControl",
                "org.kde.Solid.PowerManagement.Actions.BrightnessControl",
                "brightnessMax",
            ],
            timeout=1.5,
            env=self._env,
        )
        if rc != 0:
            return None
        try:
            data = json.loads(out).get("data")
            if isinstance(data, list) and data and int(data[0]) > 0:
                return int(data[0])
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
        return None

    def _kde_get_brightness(self) -> Optional[int]:
        max_v = self._kde_brightness_max()
        if not max_v:
            return None
        rc, out, _ = self._run(
            [
                "busctl", "--user", "--json=short", "call",
                "org.kde.Solid.PowerManagement",
                "/org/kde/Solid/PowerManagement/Actions/BrightnessControl",
                "org.kde.Solid.PowerManagement.Actions.BrightnessControl",
                "brightness",
            ],
            timeout=1.5,
            env=self._env,
        )
        if rc != 0:
            return None
        try:
            data = json.loads(out).get("data")
            if isinstance(data, list) and data:
                return clamp_int(float(data[0]) * 100.0 / max_v, 1, 100)
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
        return None

    def _kde_set_brightness(self, value: int) -> bool:
        max_v = self._kde_brightness_max()
        if not max_v:
            return False
        raw = max(1, min(max_v, int(round(max_v * value / 100.0))))
        rc, _, _ = self._run(
            [
                "busctl", "--user", "call",
                "org.kde.Solid.PowerManagement",
                "/org/kde/Solid/PowerManagement/Actions/BrightnessControl",
                "org.kde.Solid.PowerManagement.Actions.BrightnessControl",
                "setBrightness", "i", str(raw),
            ],
            timeout=1.5,
            env=self._env,
        )
        return rc == 0

    def _logind_set_brightness(self, value: int) -> bool:
        bl = self._backlight_dir
        if bl is None:
            return False
        try:
            max_v = int((bl / "max_brightness").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return False
        raw = max(1, min(max_v, int(round(max_v * value / 100.0))))
        if self._has_busctl:
            rc, _, _ = self._run(
                [
                    "busctl", "--system", "call",
                    "org.freedesktop.login1",
                    "/org/freedesktop/login1/session/auto",
                    "org.freedesktop.login1.Session",
                    "SetBrightness", "ssu", "backlight", bl.name, str(raw),
                ],
                timeout=1.5,
                env=self._env,
            )
            if rc == 0:
                return True
        if self._has_gdbus:
            rc, _, _ = self._run(
                [
                    "gdbus", "call", "--system",
                    "--dest", "org.freedesktop.login1",
                    "--object-path", "/org/freedesktop/login1/session/auto",
                    "--method", "org.freedesktop.login1.Session.SetBrightness",
                    "backlight", bl.name, str(raw),
                ],
                timeout=1.5,
                env=self._env,
            )
            if rc == 0:
                return True
        return False

    def _try_brightness_backend(self, name: str, value: int) -> bool:
        if name == "sysfs":
            return self._write_sysfs_brightness(value)
        if name == "brightnessctl" and self._has_brightnessctl:
            rc, _, _ = self._run(["brightnessctl", "-q", "set", f"{value}%"], timeout=1.5, env=self._env)
            return rc == 0
        if name == "gnome":
            return self._gnome_set_brightness(value)
        if name == "kde":
            return self._kde_set_brightness(value)
        if name == "logind":
            return self._logind_set_brightness(value)
        if name == "light" and self._has_light:
            rc, _, _ = self._run(["light", "-S", str(value)], timeout=1.5, env=self._env)
            return rc == 0
        if name == "xbacklight" and self._has_xbacklight:
            rc, _, _ = self._run(["xbacklight", "-set", str(value)], timeout=1.5, env=self._env)
            return rc == 0
        return False

    def _get_brightness_state(self) -> Dict[str, Any]:
        sysfs_val = self._read_sysfs_brightness()
        if sysfs_val is not None:
            can_write = bool(
                (self._backlight_dir and os.access(self._backlight_dir / "brightness", os.W_OK))
                or self._has_brightnessctl
                or self._brightness_backend is not None
                or self._has_light
                or self._has_xbacklight
                or ((self._has_busctl or self._has_gdbus) and os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
            )
            return {
                "available": can_write,
                "value": sysfs_val,
                "min": 1,
                "max": 100,
                "backend": self._brightness_backend or (f"sysfs:{self._backlight_dir.name}" if self._backlight_dir else "sysfs"),
                "message": "" if can_write else "No writable brightness backend found (install brightnessctl)",
            }

        if self._has_brightnessctl:
            rc, out, _ = self._run(["brightnessctl", "-m"], timeout=1.5, env=self._env)
            if rc == 0:
                val = parse_brightnessctl_machine(out)
                if val is not None:
                    return {"available": True, "value": val, "min": 1, "max": 100, "backend": "brightnessctl", "message": ""}

        gnome_val = self._gnome_get_brightness()
        if gnome_val is not None:
            return {"available": True, "value": gnome_val, "min": 1, "max": 100, "backend": "gnome", "message": ""}

        kde_val = self._kde_get_brightness()
        if kde_val is not None:
            return {"available": True, "value": kde_val, "min": 1, "max": 100, "backend": "kde", "message": ""}

        if self._has_light:
            rc, out, _ = self._run(["light", "-G"], timeout=1.5, env=self._env)
            if rc == 0:
                try:
                    return {"available": True, "value": clamp_int(float(out.strip()), 1, 100), "min": 1, "max": 100, "backend": "light", "message": ""}
                except ValueError:
                    pass

        if self._has_xbacklight:
            rc, out, _ = self._run(["xbacklight", "-get"], timeout=1.5, env=self._env)
            if rc == 0:
                try:
                    return {"available": True, "value": clamp_int(float(out.strip()), 1, 100), "min": 1, "max": 100, "backend": "xbacklight", "message": ""}
                except ValueError:
                    pass

        return {
            "available": False,
            "value": self._last_state["brightness"]["value"],
            "min": 1,
            "max": 100,
            "backend": "none",
            "message": "No laptop backlight control detected (install brightnessctl if applicable)",
        }

    def set_brightness(self, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 1, 100)
        order = ("sysfs", "brightnessctl", "gnome", "kde", "logind", "light", "xbacklight")
        with self._lock:
            cached = self._brightness_backend
        if cached and self._try_brightness_backend(cached, val):
            state = {"available": True, "value": val, "min": 1, "max": 100, "backend": cached, "message": ""}
            with self._lock:
                self._last_state["brightness"] = state
            return state
        for backend in order:
            if backend == cached:
                continue
            if self._try_brightness_backend(backend, val):
                state = {"available": True, "value": val, "min": 1, "max": 100, "backend": backend, "message": ""}
                with self._lock:
                    self._brightness_backend = backend
                    self._last_state["brightness"] = state
                return state
        state = {
            "available": False,
            "value": val,
            "min": 1,
            "max": 100,
            "backend": "none",
            "message": "Brightness write failed (install brightnessctl or check display permissions)",
        }
        with self._lock:
            self._brightness_backend = None
            self._last_state["brightness"] = state
        return state

    # ---------- Audio Output & Microphone ----------

    def _get_audio_channel(self, is_mic: bool) -> Dict[str, Any]:
        cached = self._mic_backend if is_mic else self._audio_backend
        candidates = ("wpctl", "pactl", "amixer")
        order = ([cached] + [c for c in candidates if c != cached]) if cached else list(candidates)
        for backend in order:
            res = self._read_audio_backend(backend, is_mic)
            if res is not None:
                val, muted = res
                with self._lock:
                    if is_mic:
                        self._mic_backend = backend
                    else:
                        self._audio_backend = backend
                return {"available": True, "value": val, "muted": muted, "backend": backend, "message": ""}
        prev = self._last_state["mic" if is_mic else "volume"]
        return {
            "available": False,
            "value": prev["value"],
            "muted": prev["muted"],
            "backend": "none",
            "message": "No active audio service detected (PipeWire/PulseAudio/ALSA)",
        }

    def _read_audio_backend(self, backend: str, is_mic: bool) -> Optional[Tuple[int, bool]]:
        if backend == "wpctl" and self._has_wpctl:
            target = "@DEFAULT_AUDIO_SOURCE@" if is_mic else "@DEFAULT_AUDIO_SINK@"
            rc, out, _ = self._run(["wpctl", "get-volume", target], timeout=1.5, env=self._env)
            if rc == 0:
                return parse_wpctl_volume(out)
        elif backend == "pactl" and self._has_pactl:
            kind = "source" if is_mic else "sink"
            target = "@DEFAULT_SOURCE@" if is_mic else "@DEFAULT_SINK@"
            rc1, out_v, _ = self._run(["pactl", f"get-{kind}-volume", target], timeout=1.5, env=self._env)
            rc2, out_m, _ = self._run(["pactl", f"get-{kind}-mute", target], timeout=1.5, env=self._env)
            if rc1 == 0 and rc2 == 0:
                pct = parse_pactl_percent(out_v)
                if pct is not None:
                    return pct, ("yes" in out_m.lower())
        elif backend == "amixer" and self._has_amixer:
            controls = ("Capture",) if is_mic else ("Master", "PCM")
            for ctrl in controls:
                rc, out, _ = self._run(["amixer", "-M", "sget", ctrl], timeout=1.5, env=self._env)
                if rc == 0:
                    parsed = parse_amixer_state(out)
                    if parsed is not None:
                        if is_mic:
                            self._alsa_mic_ctrl = ctrl
                        else:
                            self._alsa_sink_ctrl = ctrl
                        return parsed
        return None

    def _set_audio_level(self, is_mic: bool, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 0, 100)
        cached = self._mic_backend if is_mic else self._audio_backend
        candidates = ("wpctl", "pactl", "amixer")
        order = ([cached] + [c for c in candidates if c != cached]) if cached else list(candidates)
        for backend in order:
            ok = False
            if backend == "wpctl" and self._has_wpctl:
                target = "@DEFAULT_AUDIO_SOURCE@" if is_mic else "@DEFAULT_AUDIO_SINK@"
                rc, _, _ = self._run(
                    ["wpctl", "set-volume", "-l", "1.0", target, f"{val / 100.0:.2f}"],
                    timeout=1.5,
                    env=self._env,
                )
                ok = rc == 0
                if ok and val > 0:
                    # Keep mute status accurate by reading current mute if needed
                    pass
            elif backend == "pactl" and self._has_pactl:
                kind = "source" if is_mic else "sink"
                target = "@DEFAULT_SOURCE@" if is_mic else "@DEFAULT_SINK@"
                rc, _, _ = self._run(["pactl", f"set-{kind}-volume", target, f"{val}%"], timeout=1.5, env=self._env)
                ok = rc == 0
            elif backend == "amixer" and self._has_amixer:
                ctrl = self._alsa_mic_ctrl if is_mic else self._alsa_sink_ctrl
                rc, _, _ = self._run(["amixer", "-q", "-M", "sset", ctrl, f"{val}%"], timeout=1.5, env=self._env)
                ok = rc == 0
            if ok:
                key = "mic" if is_mic else "volume"
                with self._lock:
                    if is_mic:
                        self._mic_backend = backend
                    else:
                        self._audio_backend = backend
                    muted = bool(self._last_state[key]["muted"])
                    state = {"available": True, "value": val, "muted": muted, "backend": backend, "message": ""}
                    self._last_state[key] = state
                return state
        return {
            "available": False,
            "value": val,
            "muted": False,
            "backend": "none",
            "message": "Failed to set audio level (no active audio service)",
        }

    def _set_audio_mute(self, is_mic: bool, muted: Optional[bool]) -> Dict[str, Any]:
        cached = self._mic_backend if is_mic else self._audio_backend
        candidates = ("wpctl", "pactl", "amixer")
        order = ([cached] + [c for c in candidates if c != cached]) if cached else list(candidates)
        for backend in order:
            ok = False
            if backend == "wpctl" and self._has_wpctl:
                target = "@DEFAULT_AUDIO_SOURCE@" if is_mic else "@DEFAULT_AUDIO_SINK@"
                arg = "toggle" if muted is None else ("1" if muted else "0")
                rc, _, _ = self._run(["wpctl", "set-mute", target, arg], timeout=1.5, env=self._env)
                ok = rc == 0
            elif backend == "pactl" and self._has_pactl:
                kind = "source" if is_mic else "sink"
                target = "@DEFAULT_SOURCE@" if is_mic else "@DEFAULT_SINK@"
                arg = "toggle" if muted is None else ("1" if muted else "0")
                rc, _, _ = self._run(["pactl", f"set-{kind}-mute", target, arg], timeout=1.5, env=self._env)
                ok = rc == 0
            elif backend == "amixer" and self._has_amixer:
                ctrl = self._alsa_mic_ctrl if is_mic else self._alsa_sink_ctrl
                if muted is None:
                    arg = "toggle"
                elif is_mic:
                    arg = "nocap" if muted else "cap"
                else:
                    arg = "mute" if muted else "unmute"
                rc, _, _ = self._run(["amixer", "-q", "-M", "sset", ctrl, arg], timeout=1.5, env=self._env)
                ok = rc == 0
            if ok:
                state = self._get_audio_channel(is_mic)
                with self._lock:
                    self._last_state["mic" if is_mic else "volume"] = state
                return state
        return {
            "available": False,
            "value": 0,
            "muted": bool(muted) if muted is not None else False,
            "backend": "none",
            "message": "Failed to toggle mute (no active audio service)",
        }

    def set_volume(self, value: int) -> Dict[str, Any]:
        return self._set_audio_level(is_mic=False, value=value)

    def set_volume_mute(self, muted: Optional[bool] = None) -> Dict[str, Any]:
        return self._set_audio_mute(is_mic=False, muted=muted)

    def set_mic(self, value: int) -> Dict[str, Any]:
        return self._set_audio_level(is_mic=True, value=value)

    def set_mic_mute(self, muted: Optional[bool] = None) -> Dict[str, Any]:
        return self._set_audio_mute(is_mic=True, muted=muted)

    # ---------- Media (python-dbus MPRIS -> playerctl -> busctl -> gdbus) ----------

    def _get_session_bus(self) -> Tuple[Any, Any]:
        if not self._use_pydbus or self._dbus_unavailable:
            return None, None
        if self._dbus_bus is not None:
            return self._dbus_mod, self._dbus_bus
        try:
            import dbus  # type: ignore

            self._dbus_mod = dbus
            self._dbus_bus = dbus.SessionBus()
            return self._dbus_mod, self._dbus_bus
        except Exception:
            self._dbus_unavailable = True
            return None, None

    def _mpris_dbus_find_best(self) -> Optional[Tuple[str, Dict[str, Any]]]:
        dbus, bus = self._get_session_bus()
        if bus is None:
            return None
        try:
            names = list(bus.list_names())
        except Exception:
            self._dbus_bus = None
            return None
        players = [str(n) for n in names if str(n).startswith("org.mpris.MediaPlayer2.")]
        if not players:
            return None
        best: Optional[Tuple[int, str, Dict[str, Any]]] = None
        for svc in players:
            try:
                proxy = bus.get_object(svc, "/org/mpris/MediaPlayer2")
                props = dbus.Interface(proxy, "org.freedesktop.DBus.Properties")
                status_raw = str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus")).lower()
                meta_raw = props.Get("org.mpris.MediaPlayer2.Player", "Metadata")
                try:
                    can_seek = bool(props.Get("org.mpris.MediaPlayer2.Player", "CanSeek"))
                except Exception:
                    can_seek = True
                try:
                    can_go_next = bool(props.Get("org.mpris.MediaPlayer2.Player", "CanGoNext"))
                except Exception:
                    can_go_next = True
                try:
                    can_go_prev = bool(props.Get("org.mpris.MediaPlayer2.Player", "CanGoPrevious"))
                except Exception:
                    can_go_prev = True
                try:
                    pos_usec = int(props.Get("org.mpris.MediaPlayer2.Player", "Position"))
                except Exception:
                    pos_usec = 0
                title = str(meta_raw.get("xesam:title", "")) if hasattr(meta_raw, "get") else ""
                artist_raw = meta_raw.get("xesam:artist", []) if hasattr(meta_raw, "get") else []
                if isinstance(artist_raw, (list, tuple)):
                    artist = ", ".join(str(a) for a in artist_raw if a)
                else:
                    artist = str(artist_raw) if artist_raw else ""
                album = str(meta_raw.get("xesam:album", "")) if hasattr(meta_raw, "get") else ""
                track_id_raw = meta_raw.get("mpris:trackid", None) if hasattr(meta_raw, "get") else None
                track_id = str(track_id_raw) if track_id_raw is not None and str(track_id_raw).startswith("/") else None
                length_usec = int(meta_raw.get("mpris:length", 0)) if hasattr(meta_raw, "get") else 0
                score = (
                    (100 if status_raw == "playing" else 50 if status_raw == "paused" else 0)
                    + (20 if title else 0)
                    + (10 if can_seek else 0)
                )
                info = {
                    "status": status_raw if status_raw in ("playing", "paused", "stopped") else "unknown",
                    "title": title,
                    "artist": artist,
                    "album": album,
                    "canSeek": can_seek,
                    "canGoNext": can_go_next,
                    "canGoPrevious": can_go_prev,
                    "pos_usec": pos_usec,
                    "length_usec": length_usec,
                    "track_id": track_id,
                }
                if best is None or score > best[0]:
                    best = (score, svc, info)
            except Exception:
                continue
        if best is None:
            return None
        return best[1], best[2]

    def _mpris_dbus_get_state(self) -> Optional[Dict[str, Any]]:
        with self._dbus_lock:
            found = self._mpris_dbus_find_best()
        if found is None:
            return None
        svc, info = found
        return {
            "available": True,
            "status": info["status"],
            "title": info["title"],
            "artist": info["artist"],
            "album": info["album"],
            "player": self._friendly_player_name(svc),
            "canSeek": info["canSeek"],
            "canGoNext": info["canGoNext"],
            "canGoPrevious": info["canGoPrevious"],
            "position": round(info["pos_usec"] / 1_000_000.0, 1) if info["pos_usec"] > 0 else 0.0,
            "length": round(info["length_usec"] / 1_000_000.0, 1) if info["length_usec"] > 0 else 0.0,
            "backend": "mpris-dbus",
            "message": "",
        }

    def _mpris_dbus_action(self, action: str, offset_sec: float) -> Tuple[bool, str]:
        with self._dbus_lock:
            dbus, bus = self._get_session_bus()
            if bus is None:
                return False, ""
            found = self._mpris_dbus_find_best()
            if found is None:
                return False, "No active media player"
            svc, info = found
            try:
                proxy = bus.get_object(svc, "/org/mpris/MediaPlayer2")
                player = dbus.Interface(proxy, "org.mpris.MediaPlayer2.Player")
                props = dbus.Interface(proxy, "org.freedesktop.DBus.Properties")
                if action == "play_pause":
                    try:
                        player.PlayPause()
                    except Exception:
                        if info["status"] == "playing":
                            player.Pause()
                        else:
                            player.Play()
                    return True, ""
                if action == "next":
                    old_title = info["title"]
                    old_tid = info["track_id"]
                    try:
                        player.Next()
                    except Exception:
                        if self._is_browser_player(svc):
                            k_ok, k_msg = self._keys.send_youtube_next()
                            if k_ok:
                                return True, "Sent Shift+N"
                            return False, k_msg
                        return False, "Next track unavailable in active player"
                    if not info["canGoNext"]:
                        time.sleep(0.06)
                        try:
                            meta = props.Get("org.mpris.MediaPlayer2.Player", "Metadata")
                            new_title = str(meta.get("xesam:title", "")) if hasattr(meta, "get") else ""
                            new_tid = str(meta.get("mpris:trackid", "")) if hasattr(meta, "get") else ""
                            if new_title == old_title and new_tid == (old_tid or ""):
                                if self._is_browser_player(svc):
                                    k_ok, k_msg = self._keys.send_youtube_next()
                                    if k_ok:
                                        return True, "Sent Shift+N"
                                    return False, k_msg
                                return False, "No next track in queue"
                        except Exception:
                            return False, "No next track in queue"
                    return True, ""
                if action == "previous":
                    old_title = info["title"]
                    old_tid = info["track_id"]
                    prev_ok = False
                    try:
                        player.Previous()
                        prev_ok = True
                    except Exception:
                        prev_ok = False
                    if not prev_ok or not info["canGoPrevious"]:
                        if prev_ok:
                            time.sleep(0.06)
                            try:
                                meta = props.Get("org.mpris.MediaPlayer2.Player", "Metadata")
                                new_title = str(meta.get("xesam:title", "")) if hasattr(meta, "get") else ""
                                new_tid = str(meta.get("mpris:trackid", "")) if hasattr(meta, "get") else ""
                                if new_title != old_title or new_tid != (old_tid or ""):
                                    return True, ""
                            except Exception:
                                pass
                        if self._is_browser_player(svc):
                            k_ok, k_msg = self._keys.send_youtube_previous()
                            if k_ok:
                                return True, "Sent Shift+P"
                        # Restart current track/video if past 2s (standard player behavior)
                        if info["track_id"] and info["pos_usec"] > 2_000_000:
                            try:
                                player.SetPosition(dbus.ObjectPath(info["track_id"]), dbus.Int64(0))
                                return True, "Restarted (allow /dev/uinput for prev video)" if self._is_browser_player(svc) else "Restarted current track"
                            except Exception:
                                pass
                        if self._is_browser_player(svc):
                            return False, "No prev video (allow /dev/uinput for Shift+P)"
                        return False, "No previous track in queue"
                    return True, ""
                if action == "stop":
                    player.Stop()
                    return True, ""
                if action == "seek":
                    offset_usec = int(round(offset_sec * 1_000_000))
                    old_pos = int(info["pos_usec"])
                    seek_ok = False
                    try:
                        player.Seek(dbus.Int64(offset_usec))
                        seek_ok = True
                    except Exception:
                        seek_ok = False
                    if seek_ok:
                        time.sleep(0.03)
                        try:
                            new_pos = int(props.Get("org.mpris.MediaPlayer2.Player", "Position"))
                            if abs(new_pos - old_pos) > 50_000:
                                return True, ""
                        except Exception:
                            return True, ""
                    track_id = info.get("track_id")
                    if track_id is not None:
                        target = max(0, old_pos + offset_usec)
                        length = int(info.get("length_usec") or 0)
                        if length > 0:
                            target = min(length, target)
                        try:
                            player.SetPosition(dbus.ObjectPath(track_id), dbus.Int64(target))
                            return True, ""
                        except Exception:
                            pass
                    if seek_ok:
                        return True, ""
                    return False, "Seek unsupported by active player"
            except Exception as exc:
                return False, str(exc)
        return False, "Unsupported action"

    def _mpris_busctl_find_player(self) -> Optional[Tuple[str, str]]:
        if not self._has_busctl:
            return None
        rc, out, _ = self._run(["busctl", "--user", "--json=short", "list"], timeout=1.5, env=self._env)
        if rc != 0:
            return None
        players = parse_busctl_mpris_players(out)
        if not players:
            return None
        best: Optional[Tuple[str, str]] = None
        for svc in players:
            rc_s, out_s, _ = self._run(
                [
                    "busctl", "--user", "--json=short", "get-property",
                    svc, "/org/mpris/MediaPlayer2",
                    "org.mpris.MediaPlayer2.Player", "PlaybackStatus",
                ],
                timeout=1.0,
                env=self._env,
            )
            status = "unknown"
            if rc_s == 0:
                try:
                    raw = json.loads(out_s).get("data", "")
                    if isinstance(raw, str):
                        status = raw.lower()
                except (json.JSONDecodeError, AttributeError):
                    pass
            if status == "playing":
                return svc, status
            if best is None or (status == "paused" and best[1] != "paused"):
                best = (svc, status)
        return best

    def _mpris_gdbus_find_player(self) -> Optional[Tuple[str, str]]:
        if not self._has_gdbus:
            return None
        rc, out, _ = self._run(
            [
                "gdbus", "call", "--session",
                "--dest", "org.freedesktop.DBus",
                "--object-path", "/org/freedesktop/DBus",
                "--method", "org.freedesktop.DBus.ListNames",
            ],
            timeout=1.5,
            env=self._env,
        )
        if rc != 0:
            return None
        players = re.findall(r"org\.mpris\.MediaPlayer2\.[A-Za-z0-9._-]+", out)
        if not players:
            return None
        best: Optional[Tuple[str, str]] = None
        for svc in players:
            rc_s, out_s, _ = self._run(
                [
                    "gdbus", "call", "--session",
                    "--dest", svc,
                    "--object-path", "/org/mpris/MediaPlayer2",
                    "--method", "org.freedesktop.DBus.Properties.Get",
                    "org.mpris.MediaPlayer2.Player", "PlaybackStatus",
                ],
                timeout=1.0,
                env=self._env,
            )
            status = "unknown"
            if rc_s == 0:
                m = _GDBUS_STR_RE.search(out_s)
                if m:
                    status = m.group(1).lower()
            if status == "playing":
                return svc, status
            if best is None or (status == "paused" and best[1] != "paused"):
                best = (svc, status)
        return best

    def _is_browser_player(self, service: str) -> bool:
        low = service.lower()
        return any(hint in low for hint in _BROWSER_MPRIS_HINTS)

    def _friendly_player_name(self, service: str) -> str:
        raw = service.removeprefix("org.mpris.MediaPlayer2.")
        raw = re.sub(r"\.instance[_0-9]+$", "", raw)
        return raw.replace("_", " ").capitalize()

    def _get_media_state(self) -> Dict[str, Any]:
        if self._use_pydbus:
            pydbus_state = self._mpris_dbus_get_state()
            if pydbus_state is not None:
                return pydbus_state

        if self._has_playerctl:
            rc, out, _ = self._run(
                [
                    "playerctl", "metadata", "--format",
                    "{{status}}\t{{playerName}}\t{{title}}\t{{artist}}\t{{album}}",
                ],
                timeout=1.5,
                env=self._env,
            )
            if rc == 0 and out.strip():
                parts = out.strip().split("\t", 4)
                while len(parts) < 5:
                    parts.append("")
                return {
                    "available": True,
                    "status": parts[0].strip().lower() or "unknown",
                    "player": parts[1].strip().capitalize(),
                    "title": parts[2].strip(),
                    "artist": parts[3].strip(),
                    "album": parts[4].strip(),
                    "canSeek": True,
                    "backend": "playerctl",
                    "message": "",
                }

        if self._has_busctl:
            found = self._mpris_busctl_find_player()
            if found:
                svc, status = found
                rc_m, out_m, _ = self._run(
                    [
                        "busctl", "--user", "--json=short", "get-property",
                        svc, "/org/mpris/MediaPlayer2",
                        "org.mpris.MediaPlayer2.Player", "Metadata",
                    ],
                    timeout=1.0,
                    env=self._env,
                )
                meta = parse_busctl_metadata(out_m) if rc_m == 0 else {"title": "", "artist": "", "album": ""}
                can_seek = True
                rc_c, out_c, _ = self._run(
                    [
                        "busctl", "--user", "--json=short", "get-property",
                        svc, "/org/mpris/MediaPlayer2",
                        "org.mpris.MediaPlayer2.Player", "CanSeek",
                    ],
                    timeout=1.0,
                    env=self._env,
                )
                if rc_c == 0:
                    try:
                        can_seek = bool(json.loads(out_c).get("data", True))
                    except (json.JSONDecodeError, AttributeError):
                        pass
                return {
                    "available": True,
                    "status": status if status in ("playing", "paused", "stopped") else "unknown",
                    "title": meta["title"],
                    "artist": meta["artist"],
                    "album": meta["album"],
                    "player": self._friendly_player_name(svc),
                    "canSeek": can_seek,
                    "backend": "mpris-busctl",
                    "message": "",
                }

        if self._has_gdbus:
            found = self._mpris_gdbus_find_player()
            if found:
                svc, status = found
                return {
                    "available": True,
                    "status": status if status in ("playing", "paused", "stopped") else "unknown",
                    "title": "",
                    "artist": "",
                    "album": "",
                    "player": self._friendly_player_name(svc),
                    "canSeek": True,
                    "backend": "mpris-gdbus",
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
            "message": "No active media player detected (open Spotify, VLC, Chrome, or Firefox)",
        }

    def media_action(self, action: str, offset_sec: float = 0.0) -> Dict[str, Any]:
        valid = {"play_pause", "next", "previous", "stop", "seek"}
        if action not in valid:
            raise ValueError(f"Unknown media action: {action!r}")

        err_msg = ""
        if self._use_pydbus:
            ok, err_msg = self._mpris_dbus_action(action, offset_sec)
            if ok:
                time.sleep(0.04)
                state = self._get_media_state()
                if err_msg:
                    state["message"] = err_msg
                with self._lock:
                    self._last_state["media"] = state
                return state
            if err_msg and err_msg != "No active media player":
                # Do not silently mask an explicit player limitation with identical CLI calls
                state = self._get_media_state()
                state["message"] = err_msg
                with self._lock:
                    self._last_state["media"] = state
                return state

        if self._has_playerctl:
            cmd_map = {
                "play_pause": ["playerctl", "play-pause"],
                "next": ["playerctl", "next"],
                "previous": ["playerctl", "previous"],
                "stop": ["playerctl", "stop"],
                "seek": ["playerctl", "position", f"{abs(offset_sec):.1f}{'+' if offset_sec >= 0 else '-'}"],
            }
            rc, _, _ = self._run(cmd_map[action], timeout=1.5, env=self._env)
            if rc == 0:
                time.sleep(0.04)
                state = self._get_media_state()
                with self._lock:
                    self._last_state["media"] = state
                return state

        method_map = {
            "play_pause": "PlayPause",
            "next": "Next",
            "previous": "Previous",
            "stop": "Stop",
        }

        if self._has_busctl:
            found = self._mpris_busctl_find_player()
            if found:
                svc, _ = found
                if action == "seek":
                    usec = int(round(offset_sec * 1_000_000))
                    args = [
                        "busctl", "--user", "call",
                        svc, "/org/mpris/MediaPlayer2",
                        "org.mpris.MediaPlayer2.Player",
                        "Seek", "x", "--", str(usec),
                    ]
                else:
                    args = [
                        "busctl", "--user", "call",
                        svc, "/org/mpris/MediaPlayer2",
                        "org.mpris.MediaPlayer2.Player",
                        method_map[action],
                    ]
                rc, _, _ = self._run(args, timeout=1.5, env=self._env)
                if rc == 0:
                    state = self._get_media_state()
                    with self._lock:
                        self._last_state["media"] = state
                    return state

        if self._has_gdbus:
            found = self._mpris_gdbus_find_player()
            if found:
                svc, _ = found
                if action == "seek":
                    usec = int(round(offset_sec * 1_000_000))
                    args = [
                        "gdbus", "call", "--session",
                        "--dest", svc,
                        "--object-path", "/org/mpris/MediaPlayer2",
                        "--method", "org.mpris.MediaPlayer2.Player.Seek",
                        "--", str(usec),
                    ]
                else:
                    args = [
                        "gdbus", "call", "--session",
                        "--dest", svc,
                        "--object-path", "/org/mpris/MediaPlayer2",
                        "--method", f"org.mpris.MediaPlayer2.Player.{method_map[action]}",
                    ]
                rc, _, _ = self._run(args, timeout=1.5, env=self._env)
                if rc == 0:
                    state = self._get_media_state()
                    with self._lock:
                        self._last_state["media"] = state
                    return state

        state = self._get_media_state()
        if err_msg and not state.get("message"):
            state["message"] = err_msg
        with self._lock:
            self._last_state["media"] = state
        return state

    def get_state(self) -> Dict[str, Any]:
        brightness = self._get_brightness_state()
        volume = self._get_audio_channel(is_mic=False)
        mic = self._get_audio_channel(is_mic=True)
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

    def close(self) -> None:
        self._keys.close()
