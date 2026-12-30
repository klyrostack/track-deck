"""Deep simulated verification tests for macOS, Windows, and Linux MPRIS edge cases."""
from __future__ import annotations

import ctypes
import sys
import types
import unittest
import uuid
from unittest.mock import MagicMock, patch

from trackdeck.linux import LinuxController
from trackdeck.macos import MacOSController
from trackdeck.osd import _MacOSOSD, _WindowsOSD
from trackdeck.touchpad_macos import MTTouch
from trackdeck.touchpad_windows import _HIDP_CAPS, _HIDP_VALUE_CAPS, _RAWINPUTDEVICE
from trackdeck.windows import (
    _CLSID_MMDEVICE_ENUMERATOR,
    _GUID,
    _IID_IAUDIO_ENDPOINT_VOLUME,
    _IID_IMMDEVICE_ENUMERATOR,
    _PowerShellBrightnessWorker,
    _VK_LEFT,
    _VK_MEDIA_NEXT_TRACK,
    _VK_MEDIA_PLAY_PAUSE,
    _VK_MEDIA_PREV_TRACK,
    _VK_MEDIA_STOP,
    _VK_RIGHT,
    WindowsController,
)


class TestMacOSComprehensive(unittest.TestCase):
    def test_mttouch_offsets_match_64bit_abi(self) -> None:
        self.assertEqual(ctypes.sizeof(MTTouch), 96)
        self.assertEqual(MTTouch.identifier.offset, 16)
        self.assertEqual(MTTouch.state.offset, 20)
        self.assertEqual(MTTouch.normalized.offset, 32)
        self.assertEqual(MTTouch.size.offset, 48)
        self.assertEqual(MTTouch.absolute.offset, 72)
        self.assertEqual(MTTouch.zDensity.offset, 92)

    def test_macos_media_and_seek_script_safety(self) -> None:
        scripts = []

        def fake_run(args, timeout=1.5):
            scripts.append(args[-1])
            if args[-1] == "get volume settings":
                return 0, "output volume:60, input volume:55, alert volume:100, output muted:false", ""
            if "ASCII character 30" in args[-1]:
                return 0, "Spotify\x1eplaying\x1eTrack A\x1eArtist A\x1eAlbum A", ""
            return 0, "OK", ""

        ctrl = MacOSController(runner=fake_run)
        ctrl._has_nowplaying = False

        # Verify Spotify/Music are NEVER launched unconditionally
        st = ctrl.get_state()
        self.assertTrue(st["media"]["available"])
        self.assertIn('if application "Spotify" is running', scripts[-1])
        self.assertIn('if application "Music" is running', scripts[-1])

        # Verify seek clamps negative positions to 0
        ctrl.media_action("seek", -10.0)
        seek_script = [s for s in scripts if "player position" in s][-1]
        self.assertIn("-10.00", seek_script)
        self.assertIn("if _t < 0 then set _t to 0", seek_script)

        # Verify next / previous / play_pause issue exact AppleScript verbs
        ctrl.media_action("next")
        ctrl.media_action("previous")
        ctrl.media_action("play_pause")
        self.assertTrue(any("next track" in s for s in scripts))
        self.assertTrue(any("previous track" in s for s in scripts))
        self.assertTrue(any("playpause" in s for s in scripts))

    def test_macos_brightness_cli_fallback_and_volume_mute(self) -> None:
        calls = []

        def fake_run(args, timeout=1.5):
            calls.append(list(args))
            if args[0] == "brightness" and args[1] == "-l":
                return 0, "display 0: brightness 0.420000\n", ""
            if args[0] == "brightness":
                return 0, "", ""
            if args[-1] == "get volume settings":
                return 0, "output volume:35, input volume:missing value, alert volume:100, output muted:true", ""
            return 0, "", ""

        ctrl = MacOSController(runner=fake_run)
        ctrl._has_brightness_cli = True
        ctrl._has_nowplaying = False
        st = ctrl.get_state()
        self.assertTrue(st["brightness"]["available"])
        self.assertEqual(st["brightness"]["value"], 42)
        self.assertTrue(st["volume"]["muted"])
        self.assertFalse(st["mic"]["available"])  # missing value handled cleanly

        res = ctrl.set_brightness(88)
        self.assertEqual(res["value"], 88)
        self.assertIn(["brightness", "0.88"], calls)

    def test_macos_osd_escapes_quotes_and_backslashes(self) -> None:
        osd = _MacOSOSD()
        with patch("trackdeck.osd.run_cmd", return_value=(0, "", "")) as mocked:
            osd.show('Track "One"', "Artist\\Path", "icon", None)
            script = mocked.call_args[0][0][2]
            self.assertIn('\\"One\\"', script)
            self.assertIn("Artist\\\\Path", script)


class TestWindowsComprehensive(unittest.TestCase):
    def test_all_core_audio_guids_bytes_le(self) -> None:
        for u in (_CLSID_MMDEVICE_ENUMERATOR, _IID_IMMDEVICE_ENUMERATOR, _IID_IAUDIO_ENDPOINT_VOLUME):
            self.assertIsInstance(u, uuid.UUID)
            self.assertEqual(bytes(_GUID.from_uuid(u)), u.bytes_le)

    def test_hid_and_rawinput_struct_layouts(self) -> None:
        self.assertEqual(ctypes.sizeof(_HIDP_CAPS), 64)
        self.assertEqual(ctypes.sizeof(_HIDP_VALUE_CAPS), 72)
        self.assertEqual(_HIDP_VALUE_CAPS.UsagePage.offset, 0)
        self.assertEqual(_HIDP_VALUE_CAPS.LinkCollection.offset, 6)
        self.assertEqual(_HIDP_VALUE_CAPS.LogicalMin.offset, 40)
        self.assertEqual(_HIDP_VALUE_CAPS.LogicalMax.offset, 44)
        self.assertEqual(ctypes.sizeof(_RAWINPUTDEVICE), 16)

    def test_windows_media_actions_and_seek_key_taps(self) -> None:
        fake_media = MagicMock()
        fake_media.send_vk.return_value = True

        ctrl = WindowsController.__new__(WindowsController)
        ctrl._lock = __import__("threading").Lock()
        ctrl._last_state = {"media": {}}
        ctrl._audio = None
        ctrl._media = fake_media
        ctrl._brightness = MagicMock()

        ctrl.media_action("play_pause")
        ctrl.media_action("next")
        ctrl.media_action("previous")
        ctrl.media_action("stop")
        ctrl.media_action("seek", 10.0)
        ctrl.media_action("seek", -5.0)

        sent = [c[0][0] for c in fake_media.send_vk.call_args_list]
        self.assertEqual(
            sent,
            [
                _VK_MEDIA_PLAY_PAUSE,
                _VK_MEDIA_NEXT_TRACK,
                _VK_MEDIA_PREV_TRACK,
                _VK_MEDIA_STOP,
                _VK_RIGHT,
                _VK_RIGHT,
                _VK_LEFT,
            ],
        )

    def test_ps_brightness_worker_ipc_protocol(self) -> None:
        # Exercise the real stdin/stdout loop using a tiny fake Python worker process
        fake_worker_code = (
            "import sys\n"
            "val = 55\n"
            "for line in sys.stdin:\n"
            "    s = line.strip()\n"
            "    if s == 'QUIT': break\n"
            "    elif s == 'GET': print(f'OK {val}', flush=True)\n"
            "    elif s.startswith('SET '): val = int(s[4:]); print(f'OK {val}', flush=True)\n"
            "    else: print('ERR bad', flush=True)\n"
        )
        import subprocess

        worker = _PowerShellBrightnessWorker()
        worker._proc = subprocess.Popen(
            [sys.executable, "-c", fake_worker_code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        try:
            g1 = worker.command("GET", 50)
            self.assertTrue(g1["available"])
            self.assertEqual(g1["value"], 55)

            s1 = worker.command("SET 82", 50)
            self.assertTrue(s1["available"])
            self.assertEqual(s1["value"], 82)

            g2 = worker.command("GET", 50)
            self.assertEqual(g2["value"], 82)
        finally:
            worker.close()

    def test_windows_osd_fails_gracefully_on_non_windows(self) -> None:
        osd = _WindowsOSD()
        osd.show("Volume", "50%", "icon", 50)
        if osd._thread is not None:
            osd._thread.join(timeout=1.0)
        self.assertTrue(osd._failed)


class TestLinuxMPRISDBusEdgeCases(unittest.TestCase):
    def _build_fake_dbus(self, *, can_go_next=True, can_go_prev=False, pos=5_000_000, seek_raises=False):
        calls = []

        class FakePlayer:
            def PlayPause(self):
                calls.append("PlayPause")

            def Next(self):
                calls.append("Next")

            def Previous(self):
                calls.append("Previous")
                if not can_go_prev:
                    raise RuntimeError("not supported")

            def Seek(self, offset):
                calls.append(("Seek", int(offset)))
                if seek_raises:
                    raise RuntimeError("seek unsupported")

            def SetPosition(self, tid, target):
                calls.append(("SetPosition", str(tid), int(target)))

        class FakeProps:
            def Get(self, _iface, name):
                if name == "PlaybackStatus":
                    return "Playing"
                if name == "Metadata":
                    return {
                        "xesam:title": "Video Title",
                        "xesam:artist": ["Channel"],
                        "mpris:trackid": "/org/chromium/MediaPlayer2/TrackList/Track1",
                        "mpris:length": 60_000_000,
                    }
                if name == "CanSeek":
                    return True
                if name == "CanGoNext":
                    return can_go_next
                if name == "CanGoPrevious":
                    return can_go_prev
                if name == "Position":
                    return pos
                raise KeyError(name)

        class FakeBus:
            def list_names(self):
                return ["org.mpris.MediaPlayer2.chromium.instance123"]

            def get_object(self, svc, path):
                return (svc, path)

        fake_mod = types.SimpleNamespace(
            Int64=int,
            ObjectPath=str,
            Interface=lambda _obj, iface: FakeProps() if iface.endswith("Properties") else FakePlayer(),
            SessionBus=lambda: FakeBus(),
        )
        return fake_mod, calls

    def test_next_reports_honestly_when_no_queue(self) -> None:
        fake_mod, calls = self._build_fake_dbus(can_go_next=False)
        ctrl = LinuxController()
        ctrl._dbus_mod = fake_mod
        ctrl._dbus_bus = fake_mod.SessionBus()
        ctrl._dbus_unavailable = False
        ctrl._keys = MagicMock()
        ctrl._keys.send_youtube_next.return_value = (False, "No next/prev track (enable /dev/uinput once for YouTube Shift+N/P)")
        ok, msg = ctrl._mpris_dbus_action("next", 0.0)
        self.assertFalse(ok)
        self.assertIn("uinput", msg)
        self.assertIn("Next", calls)
        ctrl._keys.send_youtube_next.assert_called_once()

    def test_next_falls_back_to_shift_n_when_uinput_available(self) -> None:
        fake_mod, _ = self._build_fake_dbus(can_go_next=False)
        ctrl = LinuxController()
        ctrl._dbus_mod = fake_mod
        ctrl._dbus_bus = fake_mod.SessionBus()
        ctrl._dbus_unavailable = False
        ctrl._keys = MagicMock()
        ctrl._keys.send_youtube_next.return_value = (True, "")
        ok, msg = ctrl._mpris_dbus_action("next", 0.0)
        self.assertTrue(ok)
        self.assertEqual(msg, "Sent Shift+N")

    def test_previous_restarts_video_when_past_2s_and_no_prev_track(self) -> None:
        fake_mod, calls = self._build_fake_dbus(can_go_prev=False, pos=8_000_000)
        ctrl = LinuxController()
        ctrl._dbus_mod = fake_mod
        ctrl._dbus_bus = fake_mod.SessionBus()
        ctrl._dbus_unavailable = False
        ctrl._keys = MagicMock()
        ctrl._keys.send_youtube_previous.return_value = (False, "no uinput")
        ok, msg = ctrl._mpris_dbus_action("previous", 0.0)
        self.assertTrue(ok)
        self.assertIn("Restarted", msg)
        self.assertIn(("SetPosition", "/org/chromium/MediaPlayer2/TrackList/Track1", 0), calls)

    def test_previous_falls_back_to_shift_p_when_uinput_available(self) -> None:
        fake_mod, _ = self._build_fake_dbus(can_go_prev=False, pos=8_000_000)
        ctrl = LinuxController()
        ctrl._dbus_mod = fake_mod
        ctrl._dbus_bus = fake_mod.SessionBus()
        ctrl._dbus_unavailable = False
        ctrl._keys = MagicMock()
        ctrl._keys.send_youtube_previous.return_value = (True, "")
        ok, msg = ctrl._mpris_dbus_action("previous", 0.0)
        self.assertTrue(ok)
        self.assertEqual(msg, "Sent Shift+P")

    def test_seek_falls_back_to_set_position(self) -> None:
        fake_mod, calls = self._build_fake_dbus(pos=10_000_000, seek_raises=True)
        ctrl = LinuxController()
        ctrl._dbus_mod = fake_mod
        ctrl._dbus_bus = fake_mod.SessionBus()
        ctrl._dbus_unavailable = False
        ok, msg = ctrl._mpris_dbus_action("seek", 10.0)
        self.assertTrue(ok)
        self.assertEqual(msg, "")
        self.assertIn(("SetPosition", "/org/chromium/MediaPlayer2/TrackList/Track1", 20_000_000), calls)


if __name__ == "__main__":
    unittest.main()
