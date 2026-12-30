"""Cross-platform physical trackpad edge/zone monitor factory."""
from __future__ import annotations

import platform
from typing import Any, Callable, Dict, Optional

from .gestures import TrackpadAction, TrackpadGestureEngine


class NullTouchpadMonitor:
    """No-op monitor used in --demo / --no-touchpad mode or unsupported OS."""

    def __init__(self, status: str = "disabled", message: str = "") -> None:
        self._status = {
            "active": False,
            "status": status,
            "device": "",
            "backend": "none",
            "message": message,
        }

    def start(self) -> Dict[str, Any]:
        return dict(self._status)

    def status(self) -> Dict[str, Any]:
        return dict(self._status)

    def close(self) -> None:
        return


def create_touchpad_monitor(
    on_action: Callable[[TrackpadAction], None],
    get_level: Callable[[str], float],
    on_telemetry: Optional[Callable[[Dict[str, Any]], None]] = None,
    enabled: bool = True,
):
    """Instantiate the OS-appropriate raw trackpad multitouch monitor."""
    if not enabled:
        return NullTouchpadMonitor(status="disabled", message="Physical trackpad listener disabled")
    engine = TrackpadGestureEngine(on_action=on_action, get_level=get_level, on_telemetry=on_telemetry)
    system = platform.system().lower()
    if system == "linux":
        from .touchpad_linux import LinuxTouchpadMonitor

        return LinuxTouchpadMonitor(engine)
    if system == "darwin":
        from .touchpad_macos import MacOSTouchpadMonitor

        return MacOSTouchpadMonitor(engine)
    if system == "windows":
        from .touchpad_windows import WindowsTouchpadMonitor

        return WindowsTouchpadMonitor(engine)
    return NullTouchpadMonitor(status="unsupported", message=f"Unsupported OS: {platform.system()}")
