"""Core control interfaces, shared helpers, and demo simulator."""
from __future__ import annotations

import platform
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple


def clamp_int(value: Any, low: int, high: int) -> int:
    """Validate numeric input and clamp to [low, high]. Rejects bool/NaN/Inf."""
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid numeric level")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid numeric value: {value!r}") from exc
    if num != num or num in (float("inf"), float("-inf")):
        raise ValueError(f"Non-finite numeric value: {value!r}")
    return max(low, min(high, int(round(num))))


def run_cmd(
    args: List[str],
    timeout: float = 2.0,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    """Run a subprocess safely without a shell, returning (returncode, stdout, stderr)."""
    try:
        proc = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {args[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out: {args[0]}"
    except OSError as exc:
        return 1, "", str(exc)


def empty_state(platform_name: str) -> Dict[str, Any]:
    """Return canonical default state schema sent to the web UI."""
    return {
        "platform": platform_name,
        "timestamp": time.time(),
        "brightness": {
            "available": False,
            "value": 50,
            "min": 1,
            "max": 100,
            "backend": "none",
            "message": "",
        },
        "volume": {
            "available": False,
            "value": 50,
            "muted": False,
            "backend": "none",
            "message": "",
        },
        "mic": {
            "available": False,
            "value": 50,
            "muted": False,
            "backend": "none",
            "message": "",
        },
        "media": {
            "available": False,
            "status": "unknown",  # playing | paused | stopped | unknown
            "title": "",
            "artist": "",
            "album": "",
            "player": "",
            "canSeek": False,
            "backend": "none",
            "message": "",
        },
    }


class BaseController(ABC):
    """Abstract interface implemented by OS backends and DemoController."""

    platform_name: str = "unknown"

    @abstractmethod
    def get_state(self) -> Dict[str, Any]:
        """Return full control state matching empty_state() schema."""

    @abstractmethod
    def set_brightness(self, value: int) -> Dict[str, Any]:
        """Set display brightness (1..100) and return updated brightness dict."""

    @abstractmethod
    def set_volume(self, value: int) -> Dict[str, Any]:
        """Set speaker output volume (0..100) and return updated volume dict."""

    @abstractmethod
    def set_volume_mute(self, muted: Optional[bool] = None) -> Dict[str, Any]:
        """Set or toggle speaker mute (None toggles) and return updated volume dict."""

    @abstractmethod
    def set_mic(self, value: int) -> Dict[str, Any]:
        """Set microphone input volume (0..100) and return updated mic dict."""

    @abstractmethod
    def set_mic_mute(self, muted: Optional[bool] = None) -> Dict[str, Any]:
        """Set or toggle microphone mute (None toggles) and return updated mic dict."""

    @abstractmethod
    def media_action(self, action: str, offset_sec: float = 0.0) -> Dict[str, Any]:
        """Execute media action: play_pause, next, previous, stop, seek."""

    def diagnostics(self) -> Dict[str, Any]:
        """Return backend capability report for --check CLI output."""
        state = self.get_state()
        return {
            "platform": self.platform_name,
            "brightness": {
                "available": state["brightness"]["available"],
                "backend": state["brightness"]["backend"],
                "value": state["brightness"]["value"],
                "message": state["brightness"]["message"],
            },
            "volume": {
                "available": state["volume"]["available"],
                "backend": state["volume"]["backend"],
                "value": state["volume"]["value"],
                "muted": state["volume"]["muted"],
                "message": state["volume"]["message"],
            },
            "mic": {
                "available": state["mic"]["available"],
                "backend": state["mic"]["backend"],
                "value": state["mic"]["value"],
                "muted": state["mic"]["muted"],
                "message": state["mic"]["message"],
            },
            "media": {
                "available": state["media"]["available"],
                "backend": state["media"]["backend"],
                "status": state["media"]["status"],
                "player": state["media"]["player"],
                "message": state["media"]["message"],
            },
        }

    def close(self) -> None:
        """Release any persistent OS handles or helper processes."""


class DemoController(BaseController):
    """Thread-safe in-memory simulator for safe previewing and automated tests."""

    platform_name = "demo"

    _TRACKS = [
        ("Midnight Drive", "Synth Collective", "Neon Horizon"),
        ("Rain on Glass", "Lo-Fi Lab", "Late Hours"),
        ("Solar Flare", "Orbit Audio", "Deep Field"),
    ]

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._brightness = 72
        self._volume = 54
        self._volume_muted = False
        self._mic = 68
        self._mic_muted = False
        self._track_idx = 0
        self._status = "playing"

    def _brightness_dict(self) -> Dict[str, Any]:
        return {
            "available": True,
            "value": self._brightness,
            "min": 1,
            "max": 100,
            "backend": "demo",
            "message": "Simulated display brightness",
        }

    def _volume_dict(self) -> Dict[str, Any]:
        return {
            "available": True,
            "value": self._volume,
            "muted": self._volume_muted,
            "backend": "demo",
            "message": "Simulated audio output",
        }

    def _mic_dict(self) -> Dict[str, Any]:
        return {
            "available": True,
            "value": self._mic,
            "muted": self._mic_muted,
            "backend": "demo",
            "message": "Simulated microphone input",
        }

    def _media_dict(self) -> Dict[str, Any]:
        title, artist, album = self._TRACKS[self._track_idx]
        return {
            "available": True,
            "status": self._status,
            "title": title,
            "artist": artist,
            "album": album,
            "player": "Demo Player",
            "canSeek": True,
            "backend": "demo",
            "message": "",
        }

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "platform": self.platform_name,
                "timestamp": time.time(),
                "brightness": self._brightness_dict(),
                "volume": self._volume_dict(),
                "mic": self._mic_dict(),
                "media": self._media_dict(),
            }

    def set_brightness(self, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 1, 100)
        with self._lock:
            self._brightness = val
            return self._brightness_dict()

    def set_volume(self, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 0, 100)
        with self._lock:
            self._volume = val
            if val > 0 and self._volume_muted:
                self._volume_muted = False
            return self._volume_dict()

    def set_volume_mute(self, muted: Optional[bool] = None) -> Dict[str, Any]:
        with self._lock:
            self._volume_muted = (not self._volume_muted) if muted is None else bool(muted)
            return self._volume_dict()

    def set_mic(self, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 0, 100)
        with self._lock:
            self._mic = val
            if val > 0 and self._mic_muted:
                self._mic_muted = False
            return self._mic_dict()

    def set_mic_mute(self, muted: Optional[bool] = None) -> Dict[str, Any]:
        with self._lock:
            self._mic_muted = (not self._mic_muted) if muted is None else bool(muted)
            return self._mic_dict()

    def media_action(self, action: str, offset_sec: float = 0.0) -> Dict[str, Any]:
        with self._lock:
            if action == "play_pause":
                self._status = "paused" if self._status == "playing" else "playing"
            elif action == "next":
                self._track_idx = (self._track_idx + 1) % len(self._TRACKS)
                self._status = "playing"
            elif action == "previous":
                self._track_idx = (self._track_idx - 1) % len(self._TRACKS)
                self._status = "playing"
            elif action == "stop":
                self._status = "stopped"
            elif action == "seek":
                pass
            else:
                raise ValueError(f"Unknown media action: {action!r}")
            return self._media_dict()


def create_controller(demo: bool = False) -> BaseController:
    """Create the appropriate controller for the current OS (or DemoController)."""
    if demo:
        return DemoController()
    system = platform.system().lower()
    if system == "linux":
        from .linux import LinuxController

        return LinuxController()
    if system == "darwin":
        from .macos import MacOSController

        return MacOSController()
    if system == "windows":
        from .windows import WindowsController

        return WindowsController()
    raise RuntimeError(f"Unsupported operating system: {platform.system()}")
