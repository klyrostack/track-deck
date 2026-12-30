"""Hardware-agnostic single-finger physical trackpad edge/zone gesture engine.

Normalized coordinate space:
  x in [0.0, 1.0]  (0.0 = left edge, 1.0 = right edge)
  y in [0.0, 1.0]  (0.0 = top edge,  1.0 = bottom edge)

Zone layout (conservative margins to prevent accidental touches):
  - Left edge strip   (x <= 0.095, 0.24 <= y <= 0.80): 1-finger vertical slide -> Brightness
  - Right edge strip  (x >= 0.905, 0.24 <= y <= 0.80): 1-finger vertical slide -> Volume
  - Top strip         (0.10 <= x <= 0.90, y <= 0.18):
      * 0.10..0.25 -> Previous Track (tap/press)
      * 0.25..0.41 -> Backward 10s   (tap/press)
      * 0.41..0.59 -> Play / Pause   (tap/press)
      * 0.59..0.75 -> Forward 10s    (tap/press)
      * 0.75..0.90 -> Next Track     (tap/press)
      * Drag horizontally left/right anywhere along top strip -> continuous seek
  - Bottom-center     (0.38 <= x <= 0.62, y >= 0.87): tap/press -> Mic Mute toggle

Bottom-left and bottom-right corners are intentionally unmapped (passthrough).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

LEFT_EDGE_MAX = 0.095
RIGHT_EDGE_MIN = 0.905
TOP_ZONE_MAX = 0.18
TOP_LEFT_BOUND = 0.10
TOP_RIGHT_BOUND = 0.90

# 5 top-strip buttons: Prev (15%) | -10s (16%) | Play/Pause (18%) | +10s (16%) | Next (15%)
TOP_PREV_MAX = 0.25
TOP_BACK10_MAX = 0.41
TOP_PLAY_MAX = 0.59
TOP_FWD10_MAX = 0.75

SIDE_TOP_MIN = 0.24
SIDE_BOTTOM_MAX = 0.80

BOTTOM_ZONE_MIN = 0.87
MIC_LEFT_MIN = 0.38
MIC_RIGHT_MAX = 0.62

SLIDE_DEADZONE = 0.065
SLIDE_AXIS_RATIO = 1.4
SEEK_START_DEADZONE = 0.070
SEEK_STEP_DIST = 0.10
TAP_MAX_DURATION = 0.42
TAP_MAX_DRIFT = 0.055
DISCRETE_COOLDOWN_SEC = 0.25


@dataclass
class _Contact:
    cid: int
    start_x: float
    start_y: float
    x: float
    y: float
    start_ts: float
    zone: str
    locked_mode: str = "pending"
    anchor_val: Optional[float] = None
    anchor_y: float = 0.0
    anchor_x: float = 0.0
    seek_total: float = 0.0
    max_drift: float = 0.0


@dataclass
class GestureConfig:
    """Tunable parameters for physical trackpad edge/zone gestures."""

    brightness_sensitivity: float = 165.0
    volume_sensitivity: float = 165.0
    invert_edges: bool = False
    seek_step_sec: int = 5
    enabled: bool = True


@dataclass
class TrackpadAction:
    kind: str  # brightness | volume | media | media_seek | mic_mute
    value: Any = None
    zone: str = ""
    label: str = ""
    timestamp: float = field(default_factory=time.time)


def classify_zone(x: float, y: float) -> str:
    """Map initial touch coordinates (normalized 0..1) to a gesture zone."""
    if y <= TOP_ZONE_MAX:
        if x < TOP_LEFT_BOUND or x > TOP_RIGHT_BOUND:
            return "passthrough"
        if x < TOP_PREV_MAX:
            return "top_prev"
        if x < TOP_BACK10_MAX:
            return "top_back10"
        if x <= TOP_PLAY_MAX:
            return "top_play"
        if x <= TOP_FWD10_MAX:
            return "top_fwd10"
        return "top_next"
    if SIDE_TOP_MIN <= y <= SIDE_BOTTOM_MAX:
        if x <= LEFT_EDGE_MAX:
            return "brightness"
        if x >= RIGHT_EDGE_MIN:
            return "volume"
    if y >= BOTTOM_ZONE_MIN and MIC_LEFT_MIN <= x <= MIC_RIGHT_MAX:
        return "mic"
    return "passthrough"


_TOP_ZONES = ("top_prev", "top_back10", "top_play", "top_fwd10", "top_next")


class TrackpadGestureEngine:
    """Stateful, thread-safe single-finger physical trackpad zone interpreter."""

    def __init__(
        self,
        on_action: Callable[[TrackpadAction], None],
        get_level: Callable[[str], float],
        on_telemetry: Optional[Callable[[Dict[str, Any]], None]] = None,
        config: Optional[GestureConfig] = None,
    ) -> None:
        self._on_action = on_action
        self._get_level = get_level
        self._on_telemetry = on_telemetry
        self.config = config or GestureConfig()
        self._lock = threading.Lock()
        self._contacts: Dict[int, _Contact] = {}
        self._last_discrete_ts: Dict[str, float] = {}
        self._multi_touch_active = False
        self._last_telemetry_ts = 0.0
        self._last_action_label = ""
        self._last_action_ts = 0.0

    def finger_down(self, cid: int, x: float, y: float, ts: Optional[float] = None) -> None:
        now = time.monotonic() if ts is None else ts
        nx = max(0.0, min(1.0, float(x)))
        ny = max(0.0, min(1.0, float(y)))
        with self._lock:
            zone = classify_zone(nx, ny)
            c = _Contact(
                cid=cid,
                start_x=nx,
                start_y=ny,
                x=nx,
                y=ny,
                start_ts=now,
                zone=zone,
                locked_mode="passthrough" if zone == "passthrough" else "pending",
            )
            self._contacts[cid] = c
            if len(self._contacts) > 1:
                self._multi_touch_active = True
                for existing in self._contacts.values():
                    if existing.locked_mode != "consumed":
                        existing.locked_mode = "passthrough"

    def finger_move(self, cid: int, x: float, y: float, ts: Optional[float] = None) -> None:
        now = time.monotonic() if ts is None else ts
        nx = max(0.0, min(1.0, float(x)))
        ny = max(0.0, min(1.0, float(y)))
        actions = []
        with self._lock:
            c = self._contacts.get(cid)
            if c is None:
                return
            c.x = nx
            c.y = ny
            dx = nx - c.start_x
            dy = ny - c.start_y
            drift = (dx * dx + dy * dy) ** 0.5
            if drift > c.max_drift:
                c.max_drift = drift

            if not self.config.enabled or self._multi_touch_active or len(self._contacts) != 1:
                return

            if c.locked_mode == "pending":
                if c.zone in ("brightness", "volume"):
                    if abs(dx) >= 0.045 and abs(dx) > abs(dy) * 1.05:
                        c.locked_mode = "passthrough"
                    elif abs(dy) >= SLIDE_DEADZONE and abs(dy) >= abs(dx) * SLIDE_AXIS_RATIO:
                        c.locked_mode = f"slide_{c.zone}"
                        c.anchor_y = ny
                        c.anchor_val = float(self._get_level(c.zone))
                elif c.zone in _TOP_ZONES:
                    if dy >= 0.055 and dy > abs(dx) * 1.2:
                        c.locked_mode = "passthrough"
                    elif abs(dx) >= SEEK_START_DEADZONE and abs(dx) >= abs(dy) * 1.3:
                        c.locked_mode = "top_seek"
                        step = float(self.config.seek_step_sec)
                        direction = 1.0 if dx > 0 else -1.0
                        c.anchor_x = nx
                        c.seek_total = direction * step
                        sign = "+" if c.seek_total > 0 else ""
                        actions.append(
                            TrackpadAction(
                                kind="media_seek",
                                value=direction * step,
                                zone="top_seek",
                                label=f"Seek {sign}{int(c.seek_total)}s",
                            )
                        )

            elif c.locked_mode == "top_seek":
                step = float(self.config.seek_step_sec)
                delta_x = nx - c.anchor_x
                while abs(delta_x) >= SEEK_STEP_DIST:
                    direction = 1.0 if delta_x > 0 else -1.0
                    c.anchor_x += direction * SEEK_STEP_DIST
                    delta_x = nx - c.anchor_x
                    c.seek_total += direction * step
                    sign = "+" if c.seek_total > 0 else ""
                    actions.append(
                        TrackpadAction(
                            kind="media_seek",
                            value=direction * step,
                            zone="top_seek",
                            label=f"Seek {sign}{int(c.seek_total)}s",
                        )
                    )

            if c.locked_mode in ("slide_brightness", "slide_volume") and c.anchor_val is not None:
                control = "brightness" if c.locked_mode == "slide_brightness" else "volume"
                sens = (
                    self.config.brightness_sensitivity
                    if control == "brightness"
                    else self.config.volume_sensitivity
                )
                delta_y = (ny - c.anchor_y) if self.config.invert_edges else (c.anchor_y - ny)
                raw = c.anchor_val + delta_y * sens
                low = 1 if control == "brightness" else 0
                val = max(low, min(100, int(round(raw))))
                label = f"{'Brightness' if control == 'brightness' else 'Volume'} {val}%"
                actions.append(TrackpadAction(kind=control, value=val, zone=control, label=label))

        for act in actions:
            self._emit_action(act, now)

    def button_press(self, ts: Optional[float] = None) -> None:
        now = time.monotonic() if ts is None else ts
        action: Optional[TrackpadAction] = None
        with self._lock:
            if not self.config.enabled or self._multi_touch_active or len(self._contacts) != 1:
                return
            c = next(iter(self._contacts.values()))
            if c.locked_mode == "pending":
                action = self._discrete_for_zone(c.zone, now)
                if action is not None:
                    c.locked_mode = "consumed"
        if action is not None:
            self._emit_action(action, now)

    def finger_up(self, cid: int, ts: Optional[float] = None) -> None:
        now = time.monotonic() if ts is None else ts
        action: Optional[TrackpadAction] = None
        with self._lock:
            c = self._contacts.pop(cid, None)
            if c is None:
                return
            if (
                self.config.enabled
                and not self._multi_touch_active
                and c.locked_mode == "pending"
                and (now - c.start_ts) <= TAP_MAX_DURATION
                and c.max_drift <= TAP_MAX_DRIFT
            ):
                action = self._discrete_for_zone(c.zone, now)
            if not self._contacts:
                self._multi_touch_active = False
        if action is not None:
            self._emit_action(action, now)

    def frame_end(self, ts: Optional[float] = None) -> None:
        if self._on_telemetry is None:
            return
        now = time.monotonic() if ts is None else ts
        with self._lock:
            active = bool(self._contacts)
            if active and (now - self._last_telemetry_ts) < 0.033:
                return
            self._last_telemetry_ts = now
            if len(self._contacts) == 1:
                c = next(iter(self._contacts.values()))
                finger: Optional[Dict[str, Any]] = {
                    "x": round(c.x, 3),
                    "y": round(c.y, 3),
                    "zone": c.zone,
                    "mode": c.locked_mode,
                    "count": 1,
                }
            elif self._contacts:
                finger = {"x": 0.5, "y": 0.5, "zone": "multi", "mode": "passthrough", "count": len(self._contacts)}
            else:
                finger = None
            payload = {
                "finger": finger,
                "lastAction": self._last_action_label if (now - self._last_action_ts) < 1.6 else "",
            }
        self._on_telemetry(payload)

    def _allow_discrete(self, key: str, now: float) -> bool:
        prev = self._last_discrete_ts.get(key, 0.0)
        if (now - prev) < DISCRETE_COOLDOWN_SEC:
            return False
        self._last_discrete_ts[key] = now
        return True

    def _discrete_for_zone(self, zone: str, now: float) -> Optional[TrackpadAction]:
        if zone == "top_play" and self._allow_discrete("top_play", now):
            return TrackpadAction(kind="media", value="play_pause", zone=zone, label="Play / Pause")
        if zone == "top_back10" and self._allow_discrete("top_back10", now):
            return TrackpadAction(kind="media_seek", value=-10.0, zone=zone, label="Back 10s")
        if zone == "top_fwd10" and self._allow_discrete("top_fwd10", now):
            return TrackpadAction(kind="media_seek", value=10.0, zone=zone, label="Forward 10s")
        if zone == "top_prev" and self._allow_discrete("top_prev", now):
            return TrackpadAction(kind="media", value="previous", zone=zone, label="Previous")
        if zone == "top_next" and self._allow_discrete("top_next", now):
            return TrackpadAction(kind="media", value="next", zone=zone, label="Next")
        if zone == "mic" and self._allow_discrete("mic", now):
            return TrackpadAction(kind="mic_mute", value=None, zone=zone, label="Mic")
        return None

    def _emit_action(self, action: TrackpadAction, now: float) -> None:
        with self._lock:
            self._last_action_label = action.label
            self._last_action_ts = now
        self._on_action(action)
