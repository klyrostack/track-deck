"""Unit tests for TrackDeck validation, DemoController, and Linux/macOS/Windows adapters."""
from __future__ import annotations

import json
import uuid
import unittest

from trackdeck.controller import DemoController, clamp_int
from trackdeck.linux import (
    LinuxController,
    parse_amixer_state,
    parse_brightnessctl_machine,
    parse_busctl_metadata,
    parse_busctl_mpris_players,
    parse_pactl_percent,
    parse_wpctl_volume,
)
from trackdeck.macos import (
    MacOSController,
    parse_macos_media_output,
    parse_macos_volume_settings,
)
from trackdeck.windows import _GUID, parse_ps_brightness_line


class TestClampInt(unittest.TestCase):
    def test_valid_and_clamping(self) -> None:
        self.assertEqual(clamp_int(50, 0, 100), 50)
        self.assertEqual(clamp_int(50.6, 0, 100), 51)
        self.assertEqual(clamp_int(-10, 0, 100), 0)
        self.assertEqual(clamp_int(0, 1, 100), 1)
        self.assertEqual(clamp_int(140, 0, 100), 100)

    def test_rejects_bad_inputs(self) -> None:
        for bad in (True, False, None, "abc", float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                clamp_int(bad, 0, 100)


class TestDemoController(unittest.TestCase):
    def test_full_cycle(self) -> None:
        c = DemoController()
        self.assertEqual(c.set_brightness(0)["value"], 1)
        self.assertEqual(c.set_brightness(95)["value"], 95)
        self.assertEqual(c.set_volume(42)["value"], 42)
        self.assertTrue(c.set_volume_mute(True)["muted"])
        self.assertFalse(c.set_volume_mute(None)["muted"])
        self.assertEqual(c.set_mic(88)["value"], 88)
        self.assertTrue(c.set_mic_mute(True)["muted"])
        self.assertFalse(c.set_mic_mute(False)["muted"])
        t0 = c.get_state()["media"]["title"]
        t1 = c.media_action("next")["title"]
        self.assertNotEqual(t0, t1)
        self.assertEqual(c.media_action("previous")["title"], t0)
        self.assertEqual(c.media_action("play_pause")["status"], "paused")
        self.assertEqual(c.media_action("play_pause")["status"], "playing")
        with self.assertRaises(ValueError):
            c.media_action("explode")


class TestLinuxParsersAndFallback(unittest.TestCase):
    def test_wpctl_parser(self) -> None:
        self.assertEqual(parse_wpctl_volume("Volume: 0.45\n"), (45, False))
        self.assertEqual(parse_wpctl_volume("Volume: 1.00 [MUTED]\n"), (100, True))
        self.assertEqual(parse_wpctl_volume("Volume: 1.25\n"), (100, False))
        self.assertIsNone(parse_wpctl_volume("Error: no sink"))

    def test_pactl_parser(self) -> None:
        out = "Volume: front-left: 32768 /  50% / -18.06 dB,   front-right: 39321 /  60% / -13.31 dB"
        self.assertEqual(parse_pactl_percent(out), 55)
        self.assertIsNone(parse_pactl_percent("invalid"))

    def test_amixer_parser(self) -> None:
        out = (
            "Simple mixer control 'Master',0\n"
            "  Front Left: Playback 42 [64%] [-12.00dB] [off]\n"
            "  Front Right: Playback 42 [64%] [-12.00dB] [off]\n"
        )
        self.assertEqual(parse_amixer_state(out), (64, True))
        out_on = out.replace("[off]", "[on]")
        self.assertEqual(parse_amixer_state(out_on), (64, False))

    def test_brightnessctl_parser(self) -> None:
        self.assertEqual(parse_brightnessctl_machine("intel_backlight,backlight,9600,50%,19200\n"), 50)
        self.assertEqual(parse_brightnessctl_machine("intel_backlight,backlight,0,0%,19200\n"), 1)
        self.assertIsNone(parse_brightnessctl_machine("bad"))

    def test_busctl_mpris_parsers(self) -> None:
        listing = json.dumps([
            {"name": "org.freedesktop.DBus"},
            {"name": "org.mpris.MediaPlayer2.spotify"},
            {"name": "org.mpris.MediaPlayer2.firefox.instance_1_42"},
        ])
        self.assertEqual(
            parse_busctl_mpris_players(listing),
            ["org.mpris.MediaPlayer2.spotify", "org.mpris.MediaPlayer2.firefox.instance_1_42"],
        )
        meta_json = json.dumps({
            "type": "a{sv}",
            "data": {
                "xesam:title": {"type": "s", "data": "Echoes"},
                "xesam:artist": {"type": "as", "data": ["Pink Floyd", "Live"]},
                "xesam:album": {"type": "s", "data": "Meddle"},
            },
        })
        self.assertEqual(
            parse_busctl_metadata(meta_json),
            {"title": "Echoes", "artist": "Pink Floyd, Live", "album": "Meddle"},
        )

    def test_linux_controller_mocked_wpctl_and_busctl(self) -> None:
        calls = []

        def fake_run(args, timeout=2.0, env=None):
            calls.append(list(args))
            if args[:2] == ["wpctl", "get-volume"]:
                if "SOURCE" in args[2]:
                    return 0, "Volume: 0.72 [MUTED]\n", ""
                return 0, "Volume: 0.35\n", ""
            if args[:2] == ["wpctl", "set-volume"]:
                return 0, "", ""
            if args[:2] == ["wpctl", "set-mute"]:
                return 0, "", ""
            if args[:4] == ["busctl", "--user", "--json=short", "list"]:
                return 0, json.dumps([{"name": "org.mpris.MediaPlayer2.firefox.instance_1_1"}]), ""
            if args[-1] == "PlaybackStatus":
                return 0, json.dumps({"type": "s", "data": "Playing"}), ""
            if args[-1] == "Metadata":
                return 0, json.dumps({"type": "a{sv}", "data": {"xesam:title": {"type": "s", "data": "Song"}}}), ""
            if args[-1] == "CanSeek":
                return 0, json.dumps({"type": "b", "data": True}), ""
            if args[0] == "busctl" and "Seek" in args:
                return 0, "", ""
            if args[0] == "busctl" and "PlayPause" in args:
                return 0, "", ""
            return 1, "", "unsupported"

        ctrl = LinuxController(runner=fake_run)
        ctrl._has_wpctl = True
        ctrl._has_busctl = True
        ctrl._has_playerctl = False
        state = ctrl.get_state()
        self.assertEqual(state["volume"]["value"], 35)
        self.assertFalse(state["volume"]["muted"])
        self.assertEqual(state["mic"]["value"], 72)
        self.assertTrue(state["mic"]["muted"])
        self.assertEqual(state["media"]["player"], "Firefox")
        self.assertEqual(state["media"]["title"], "Song")

        ctrl.set_volume(80)
        self.assertTrue(any(c[:4] == ["wpctl", "set-volume", "-l", "1.0"] and c[-1] == "0.80" for c in calls))

        ctrl.media_action("seek", -5.0)
        self.assertTrue(any("Seek" in c and "--" in c and "-5000000" in c for c in calls))

    def test_linux_audio_falls_back_from_wpctl_to_amixer(self) -> None:
        def fake_run(args, timeout=2.0, env=None):
            if args[0] == "wpctl":
                return 1, "", "Could not connect to PipeWire"
            if args[0] == "pactl":
                return 1, "", "Connection refused"
            if args[:3] == ["amixer", "-M", "sget"]:
                return 0, "Front Left: Playback 50 [77%] [on]\n", ""
            return 1, "", ""

        ctrl = LinuxController(runner=fake_run)
        ctrl._has_wpctl = True
        ctrl._has_pactl = True
        ctrl._has_amixer = True
        vol = ctrl._get_audio_channel(is_mic=False)
        self.assertTrue(vol["available"])
        self.assertEqual(vol["backend"], "amixer")
        self.assertEqual(vol["value"], 77)
        self.assertFalse(vol["muted"])


class TestMacOSParsersAndController(unittest.TestCase):
    def test_volume_settings_parser(self) -> None:
        out = "output volume:48, input volume:73, alert volume:100, output muted:true"
        self.assertEqual(
            parse_macos_volume_settings(out),
            {"output_volume": 48, "input_volume": 73, "output_muted": True},
        )
        hdmi = "output volume:missing value, input volume:missing value, alert volume:100, output muted:missing value"
        self.assertEqual(
            parse_macos_volume_settings(hdmi),
            {"output_volume": None, "input_volume": None, "output_muted": False},
        )

    def test_media_output_parser(self) -> None:
        raw = "Spotify\x1eplaying\x1eNightcall\x1eKavinsky\x1eOutRun"
        parsed = parse_macos_media_output(raw)
        self.assertEqual(parsed["player"], "Spotify")
        self.assertEqual(parsed["status"], "playing")
        self.assertEqual(parsed["title"], "Nightcall")
        self.assertIsNone(parse_macos_media_output("NONE"))

    def test_mic_mute_saves_and_restores_level(self) -> None:
        cmds = []
        state = {"in_vol": 62}

        def fake_run(args, timeout=1.5):
            cmds.append(args[-1])
            if args[-1] == "get volume settings":
                return 0, f"output volume:50, input volume:{state['in_vol']}, alert volume:100, output muted:false", ""
            if "set volume input volume " in args[-1]:
                state["in_vol"] = int(args[-1].split()[-1])
                return 0, "", ""
            return 0, "NONE", ""

        ctrl = MacOSController(runner=fake_run)
        ctrl._has_nowplaying = False
        muted = ctrl.set_mic_mute(True)
        self.assertTrue(muted["muted"])
        self.assertEqual(state["in_vol"], 0)
        unmuted = ctrl.set_mic_mute(False)
        self.assertFalse(unmuted["muted"])
        self.assertEqual(state["in_vol"], 62)


class TestWindowsHelpers(unittest.TestCase):
    def test_guid_bytes_match_uuid_le(self) -> None:
        sample = uuid.UUID("5CDF2C82-841E-4546-9722-0CF74078229A")
        guid = _GUID.from_uuid(sample)
        self.assertEqual(bytes(guid), sample.bytes_le)

    def test_ps_brightness_line_parser(self) -> None:
        ok = parse_ps_brightness_line("OK 64\n")
        self.assertTrue(ok["available"])
        self.assertEqual(ok["value"], 64)
        self.assertEqual(ok["backend"], "wmi-ps")

        unavail = parse_ps_brightness_line("UNAVAIL No ACPI laptop display detected")
        self.assertFalse(unavail["available"])
        self.assertIn("ACPI", unavail["message"])

        err = parse_ps_brightness_line("ERR Access denied")
        self.assertFalse(err["available"])
        self.assertEqual(err["message"], "Access denied")


if __name__ == "__main__":
    unittest.main()
