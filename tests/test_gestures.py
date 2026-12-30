"""Tests for physical trackpad gesture engine, anti-accidental-touch guards, evdev, OSD, and ABIs."""
from __future__ import annotations

import ctypes
import unittest

from trackdeck.gestures import GestureConfig, TrackpadGestureEngine, classify_zone
from trackdeck.osd import _ascii_bar, _pick_icon
from trackdeck.touchpad_linux import (
    _ABS_MT_POSITION_X,
    _ABS_MT_POSITION_Y,
    _ABS_MT_SLOT,
    _ABS_MT_TRACKING_ID,
    _BTN_LEFT,
    _EV_ABS,
    _EV_KEY,
    _EV_SYN,
    _INPUT_EVENT_STRUCT,
    _SYN_REPORT,
    EvdevMTDecoder,
    find_linux_touchpad,
)
from trackdeck.touchpad_macos import MTTouch
from trackdeck.touchpad_windows import _HIDP_CAPS, _HIDP_VALUE_CAPS


def _ev(ev_type: int, code: int, value: int) -> bytes:
    return _INPUT_EVENT_STRUCT.pack(0, 0, ev_type, code, value)


class TestGestureZones(unittest.TestCase):
    def test_zone_classification_and_removed_corners(self) -> None:
        self.assertEqual(classify_zone(0.05, 0.50), "brightness")
        self.assertEqual(classify_zone(0.95, 0.50), "volume")
        self.assertEqual(classify_zone(0.17, 0.10), "top_prev")
        self.assertEqual(classify_zone(0.33, 0.10), "top_back10")
        self.assertEqual(classify_zone(0.50, 0.10), "top_play")
        self.assertEqual(classify_zone(0.67, 0.10), "top_fwd10")
        self.assertEqual(classify_zone(0.83, 0.10), "top_next")
        self.assertEqual(classify_zone(0.50, 0.93), "mic")

        # Bottom-left and bottom-right corners MUST be passthrough (no dim/mute accidents)
        self.assertEqual(classify_zone(0.05, 0.93), "passthrough")
        self.assertEqual(classify_zone(0.95, 0.93), "passthrough")

        # Wider inner margins prevent accidental edge brushes during normal mousing
        self.assertEqual(classify_zone(0.12, 0.50), "passthrough")
        self.assertEqual(classify_zone(0.88, 0.50), "passthrough")
        self.assertEqual(classify_zone(0.05, 0.21), "passthrough")
        self.assertEqual(classify_zone(0.05, 0.83), "passthrough")
        self.assertEqual(classify_zone(0.50, 0.50), "passthrough")

    def test_anti_accidental_edge_rejections(self) -> None:
        actions = []
        eng = TrackpadGestureEngine(on_action=lambda a: actions.append(a), get_level=lambda _: 50.0)

        # Tiny brush (< SLIDE_DEADZONE 0.065) does NOT trigger
        eng.finger_down(1, 0.04, 0.50, ts=0.0)
        eng.finger_move(1, 0.04, 0.46, ts=0.05)
        eng.finger_up(1, ts=0.10)
        self.assertEqual(actions, [])

        # Diagonal/inward thumb pull from edge into center locks to passthrough
        eng.finger_down(2, 0.04, 0.50, ts=1.0)
        eng.finger_move(2, 0.10, 0.47, ts=1.05)
        eng.finger_move(2, 0.12, 0.25, ts=1.10)
        eng.finger_up(2, ts=1.15)
        self.assertEqual(actions, [])

        # Bottom-left and bottom-right corner taps do NOTHING
        eng.finger_down(3, 0.04, 0.94, ts=2.0)
        eng.finger_up(3, ts=2.10)
        eng.finger_down(4, 0.96, 0.94, ts=3.0)
        eng.finger_up(4, ts=3.10)
        self.assertEqual(actions, [])

        # Center drag crossing onto edge stays passthrough
        eng.finger_down(5, 0.50, 0.50, ts=4.0)
        eng.finger_move(5, 0.96, 0.25, ts=4.05)
        eng.finger_up(5, ts=4.10)
        self.assertEqual(actions, [])

        # Two fingers disable edge gestures completely
        eng.finger_down(6, 0.96, 0.60, ts=5.0)
        eng.finger_down(7, 0.50, 0.50, ts=5.01)
        eng.finger_move(6, 0.96, 0.25, ts=5.05)
        eng.finger_up(6, ts=5.10)
        eng.finger_up(7, ts=5.11)
        self.assertEqual(actions, [])

    def test_deliberate_edge_slides(self) -> None:
        actions = []
        eng = TrackpadGestureEngine(
            on_action=lambda a: actions.append(a),
            get_level=lambda _: 40.0,
            config=GestureConfig(volume_sensitivity=100.0, brightness_sensitivity=100.0),
        )
        # Right edge deliberate slide up -> volume increases
        eng.finger_down(1, 0.96, 0.72, ts=0.0)
        eng.finger_move(1, 0.96, 0.64, ts=0.05)  # delta 0.08 >= 0.065 (anchor = 0.64, 40%)
        eng.finger_move(1, 0.96, 0.44, ts=0.10)  # +20% -> 60%
        eng.finger_move(1, 0.96, 0.74, ts=0.15)  # -10% -> 30%
        eng.finger_up(1, ts=0.20)
        self.assertTrue(all(a.kind == "volume" for a in actions))
        self.assertEqual(actions[-2].value, 60)
        self.assertEqual(actions[-1].value, 30)

        # Left edge deliberate slide up -> brightness increases
        actions.clear()
        eng.finger_down(2, 0.04, 0.72, ts=1.0)
        eng.finger_move(2, 0.04, 0.64, ts=1.05)
        eng.finger_move(2, 0.04, 0.34, ts=1.10)  # +30% -> 70%
        eng.finger_up(2, ts=1.15)
        self.assertTrue(all(a.kind == "brightness" for a in actions))
        self.assertEqual(actions[-1].value, 70)

    def test_top_media_taps_and_mic(self) -> None:
        actions = []
        eng = TrackpadGestureEngine(on_action=lambda a: actions.append(a), get_level=lambda _: 50.0)
        eng.finger_down(1, 0.50, 0.09, ts=1.0)
        eng.button_press(ts=1.04)
        eng.finger_up(1, ts=1.10)

        eng.finger_down(2, 0.17, 0.09, ts=2.0)
        eng.finger_up(2, ts=2.12)
        eng.finger_down(3, 0.33, 0.09, ts=3.0)
        eng.finger_up(3, ts=3.12)
        eng.finger_down(4, 0.67, 0.09, ts=4.0)
        eng.finger_up(4, ts=4.12)
        eng.finger_down(5, 0.83, 0.09, ts=5.0)
        eng.finger_up(5, ts=5.12)
        eng.finger_down(6, 0.50, 0.94, ts=6.0)
        eng.finger_up(6, ts=6.10)

        self.assertEqual(
            [(a.kind, a.value) for a in actions],
            [
                ("media", "play_pause"),
                ("media", "previous"),
                ("media_seek", -10.0),
                ("media_seek", 10.0),
                ("media", "next"),
                ("mic_mute", None),
            ],
        )

    def test_top_strip_youtube_seek_drag_forward_and_back(self) -> None:
        actions = []
        eng = TrackpadGestureEngine(
            on_action=lambda a: actions.append(a),
            get_level=lambda _: 50.0,
            config=GestureConfig(seek_step_sec=5),
        )
        eng.finger_down(1, 0.25, 0.09, ts=1.0)
        eng.finger_move(1, 0.34, 0.09, ts=1.05)  # +0.09 >= 0.070 (+5s)
        eng.finger_move(1, 0.45, 0.09, ts=1.10)  # +0.11 >= 0.10 (+10s)
        eng.finger_move(1, 0.56, 0.09, ts=1.15)  # +0.11 >= 0.10 (+15s)
        eng.finger_up(1, ts=1.20)
        self.assertEqual([(a.kind, a.value, a.label) for a in actions], [
            ("media_seek", 5.0, "Seek +5s"),
            ("media_seek", 5.0, "Seek +10s"),
            ("media_seek", 5.0, "Seek +15s"),
        ])

        actions.clear()
        eng.config.seek_step_sec = 10
        eng.finger_down(2, 0.70, 0.09, ts=2.0)
        eng.finger_move(2, 0.61, 0.09, ts=2.05)
        eng.finger_up(2, ts=2.10)
        self.assertEqual([(a.kind, a.value, a.label) for a in actions], [("media_seek", -10.0, "Seek -10s")])


class TestEvdevOSDAndStructABIs(unittest.TestCase):
    def test_evdev_decoder_right_edge_and_top_press(self) -> None:
        actions = []
        eng = TrackpadGestureEngine(
            on_action=lambda a: actions.append(a),
            get_level=lambda _: 50.0,
            config=GestureConfig(volume_sensitivity=100.0),
        )
        dec = EvdevMTDecoder(eng, min_x=0, max_x=1000, min_y=0, max_y=1000)

        stream = b"".join([
            _ev(_EV_ABS, _ABS_MT_SLOT, 0),
            _ev(_EV_ABS, _ABS_MT_TRACKING_ID, 42),
            _ev(_EV_ABS, _ABS_MT_POSITION_X, 960),
            _ev(_EV_ABS, _ABS_MT_POSITION_Y, 720),
            _ev(_EV_SYN, _SYN_REPORT, 0),
            _ev(_EV_ABS, _ABS_MT_POSITION_Y, 640),  # crosses 0.065 deadzone
            _ev(_EV_SYN, _SYN_REPORT, 0),
            _ev(_EV_ABS, _ABS_MT_POSITION_Y, 340),  # +30% -> 80%
            _ev(_EV_SYN, _SYN_REPORT, 0),
            _ev(_EV_ABS, _ABS_MT_TRACKING_ID, -1),
            _ev(_EV_SYN, _SYN_REPORT, 0),
        ])
        dec.feed_bytes(stream, ts=10.0)
        self.assertTrue(any(a.kind == "volume" and a.value == 80 for a in actions))

        press_stream = b"".join([
            _ev(_EV_ABS, _ABS_MT_TRACKING_ID, 43),
            _ev(_EV_ABS, _ABS_MT_POSITION_X, 500),
            _ev(_EV_ABS, _ABS_MT_POSITION_Y, 90),
            _ev(_EV_SYN, _SYN_REPORT, 0),
            _ev(_EV_KEY, _BTN_LEFT, 1),
            _ev(_EV_SYN, _SYN_REPORT, 0),
            _ev(_EV_ABS, _ABS_MT_TRACKING_ID, -1),
            _ev(_EV_SYN, _SYN_REPORT, 0),
        ])
        dec.feed_bytes(press_stream, ts=11.0)
        self.assertTrue(any(a.kind == "media" and a.value == "play_pause" for a in actions))

    def test_osd_helpers(self) -> None:
        self.assertIn("50%", _ascii_bar(50))
        self.assertEqual(_pick_icon("brightness", 80), "display-brightness-symbolic")
        self.assertEqual(_pick_icon("volume", 80, muted=True), "audio-volume-muted-symbolic")
        self.assertEqual(_pick_icon("mic", None, muted=True), "microphone-sensitivity-muted-symbolic")
        self.assertEqual(_pick_icon("seek_fwd", None), "media-seek-forward-symbolic")

    def test_detects_linux_touchpad_on_this_machine(self) -> None:
        found = find_linux_touchpad()
        if found is not None:
            path, name = found
            self.assertTrue(path.startswith("/dev/input/event"))
            self.assertTrue(len(name) > 0)

    def test_cross_platform_struct_sizes(self) -> None:
        self.assertEqual(ctypes.sizeof(MTTouch), 96)
        self.assertEqual(ctypes.sizeof(_HIDP_CAPS), 64)
        self.assertEqual(ctypes.sizeof(_HIDP_VALUE_CAPS), 72)


if __name__ == "__main__":
    unittest.main()
