"""Windows backend (zero external Python dependencies).

Brightness: Persistent PowerShell worker using WmiMonitorBrightness /
            WmiMonitorBrightnessMethods (single startup, fast stdin/stdout loop)
Audio/Mic:  Native Win32 Core Audio COM via ctypes (sub-millisecond latency)
Media:      Native Win32 SendInput hardware media keys (sub-millisecond latency)
"""
from __future__ import annotations

import ctypes
import shutil
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Dict, Optional

from .controller import BaseController, clamp_int, empty_state

# Core Audio COM constants (verified against Windows SDK mmdeviceapi.h / endpointvolume.h)
_CLSID_MMDEVICE_ENUMERATOR = uuid.UUID("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_IMMDEVICE_ENUMERATOR = uuid.UUID("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_IAUDIO_ENDPOINT_VOLUME = uuid.UUID("5CDF2C82-841E-4546-9722-0CF74078229A")
_CLSCTX_ALL = 23  # INPROC_SERVER | INPROC_HANDLER | LOCAL_SERVER | REMOTE_SERVER
_COINIT_MULTITHREADED = 0x0
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106
_E_RENDER = 0
_E_CAPTURE = 1
_E_MULTIMEDIA = 1

# Win32 SendInput media virtual keys
_INPUT_KEYBOARD = 1
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_VK_MEDIA_NEXT_TRACK = 0xB0
_VK_MEDIA_PREV_TRACK = 0xB1
_VK_MEDIA_STOP = 0xB2
_VK_MEDIA_PLAY_PAUSE = 0xB3
_VK_LEFT = 0x25
_VK_RIGHT = 0x27

_CREATE_NO_WINDOW = 0x08000000

_PS_BRIGHTNESS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line -or $line -eq 'QUIT') { break }
    try {
        if ($line -eq 'GET') {
            $m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness | Select-Object -First 1
            if ($null -eq $m) {
                [Console]::Out.WriteLine('UNAVAIL No ACPI laptop display detected')
            } else {
                [Console]::Out.WriteLine("OK $([int]$m.CurrentBrightness)")
            }
        } elseif ($line -match '^SET (\d+)$') {
            $val = [uint32]$Matches[1]
            if ($val -lt 1) { $val = 1 }
            if ($val -gt 100) { $val = 100 }
            $ms = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods
            if ($null -eq $ms) {
                [Console]::Out.WriteLine('UNAVAIL No ACPI laptop display detected')
            } else {
                foreach ($m in $ms) {
                    Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{ Brightness = $val; Timeout = [uint32]1 } | Out-Null
                }
                [Console]::Out.WriteLine("OK $val")
            }
        } else {
            [Console]::Out.WriteLine('ERR Unknown command')
        }
    } catch {
        [Console]::Out.WriteLine("ERR $($_.Exception.Message -replace '[\r\n]+',' ')")
    }
    [Console]::Out.Flush()
}
"""


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_uuid(cls, value: uuid.UUID) -> "_GUID":
        return cls.from_buffer_copy(value.bytes_le)


def parse_ps_brightness_line(line: str) -> Dict[str, Any]:
    """Parse a single line returned by the persistent PowerShell brightness worker."""
    text = line.strip()
    if text.startswith("OK "):
        try:
            val = clamp_int(int(text[3:].strip()), 1, 100)
            return {"available": True, "value": val, "min": 1, "max": 100, "backend": "wmi-ps", "message": ""}
        except ValueError:
            pass
    if text.startswith("UNAVAIL "):
        return {"available": False, "value": 50, "min": 1, "max": 100, "backend": "none", "message": text[8:].strip()}
    msg = text[4:].strip() if text.startswith("ERR ") else (text or "Brightness worker returned no response")
    return {"available": False, "value": 50, "min": 1, "max": 100, "backend": "none", "message": msg}


class _CoreAudioWindows:
    """Thread-safe native Core Audio endpoint volume/mute via ctypes COM."""

    def __init__(self) -> None:
        self._ole32 = ctypes.WinDLL("ole32")
        self._tls = threading.local()

        self._ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self._ole32.CoInitializeEx.restype = ctypes.c_long
        self._ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self._ole32.CoCreateInstance.restype = ctypes.c_long

        self._clsid_enum = _GUID.from_uuid(_CLSID_MMDEVICE_ENUMERATOR)
        self._iid_enum = _GUID.from_uuid(_IID_IMMDEVICE_ENUMERATOR)
        self._iid_vol = _GUID.from_uuid(_IID_IAUDIO_ENDPOINT_VOLUME)

    def _ensure_com(self) -> None:
        if getattr(self._tls, "initialized", False):
            return
        hr = self._ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        if hr in (0, 1, _RPC_E_CHANGED_MODE):
            self._tls.initialized = True
        else:
            raise OSError(f"CoInitializeEx failed: HRESULT {hr:#x}")

    @staticmethod
    def _vtbl(ptr: ctypes.c_void_p):
        return ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents

    @classmethod
    def _release(cls, ptr: Optional[ctypes.c_void_p]) -> None:
        if ptr and ptr.value:
            fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(cls._vtbl(ptr)[2])
            fn(ptr)

    def _with_endpoint(self, data_flow: int, callback):
        self._ensure_com()
        enumerator = ctypes.c_void_p()
        device = ctypes.c_void_p()
        endpoint = ctypes.c_void_p()
        try:
            hr = self._ole32.CoCreateInstance(
                ctypes.byref(self._clsid_enum),
                None,
                _CLSCTX_ALL,
                ctypes.byref(self._iid_enum),
                ctypes.byref(enumerator),
            )
            if hr != 0 or not enumerator.value:
                raise OSError(f"CoCreateInstance failed: HRESULT {hr:#x}")

            # IMMDeviceEnumerator::GetDefaultAudioEndpoint (vtable index 4)
            get_default = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_void_p),
            )(self._vtbl(enumerator)[4])
            hr = get_default(enumerator, data_flow, _E_MULTIMEDIA, ctypes.byref(device))
            if hr != 0 or not device.value:
                raise OSError(f"GetDefaultAudioEndpoint failed: HRESULT {hr:#x}")

            # IMMDevice::Activate (vtable index 3)
            activate = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p,
                ctypes.POINTER(_GUID),
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            )(self._vtbl(device)[3])
            hr = activate(device, ctypes.byref(self._iid_vol), _CLSCTX_ALL, None, ctypes.byref(endpoint))
            if hr != 0 or not endpoint.value:
                raise OSError(f"IMMDevice::Activate failed: HRESULT {hr:#x}")

            return callback(endpoint)
        finally:
            self._release(endpoint)
            self._release(device)
            self._release(enumerator)

    def get(self, is_mic: bool) -> Dict[str, Any]:
        flow = _E_CAPTURE if is_mic else _E_RENDER

        def _op(ep: ctypes.c_void_p):
            level = ctypes.c_float(0.0)
            muted = ctypes.c_int(0)
            # GetMasterVolumeLevelScalar (index 9)
            get_vol = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_float)
            )(self._vtbl(ep)[9])
            hr = get_vol(ep, ctypes.byref(level))
            if hr != 0:
                raise OSError(f"GetMasterVolumeLevelScalar failed: {hr:#x}")
            # GetMute (index 15)
            get_mute = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)
            )(self._vtbl(ep)[15])
            hr = get_mute(ep, ctypes.byref(muted))
            if hr != 0:
                raise OSError(f"GetMute failed: {hr:#x}")
            return clamp_int(level.value * 100.0, 0, 100), bool(muted.value)

        val, is_muted = self._with_endpoint(flow, _op)
        return {"available": True, "value": val, "muted": is_muted, "backend": "coreaudio-com", "message": ""}

    def set_level(self, is_mic: bool, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 0, 100)
        flow = _E_CAPTURE if is_mic else _E_RENDER

        def _op(ep: ctypes.c_void_p):
            # SetMasterVolumeLevelScalar (index 7)
            set_vol = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_float, ctypes.c_void_p
            )(self._vtbl(ep)[7])
            hr = set_vol(ep, ctypes.c_float(val / 100.0), None)
            if hr != 0:
                raise OSError(f"SetMasterVolumeLevelScalar failed: {hr:#x}")
            muted = ctypes.c_int(0)
            get_mute = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)
            )(self._vtbl(ep)[15])
            get_mute(ep, ctypes.byref(muted))
            return bool(muted.value)

        is_muted = self._with_endpoint(flow, _op)
        return {"available": True, "value": val, "muted": is_muted, "backend": "coreaudio-com", "message": ""}

    def set_mute(self, is_mic: bool, muted: Optional[bool]) -> Dict[str, Any]:
        flow = _E_CAPTURE if is_mic else _E_RENDER

        def _op(ep: ctypes.c_void_p):
            cur_mute = ctypes.c_int(0)
            get_mute = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)
            )(self._vtbl(ep)[15])
            if muted is None:
                get_mute(ep, ctypes.byref(cur_mute))
                target = 0 if cur_mute.value else 1
            else:
                target = 1 if muted else 0
            # SetMute (index 14)
            set_mute = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p
            )(self._vtbl(ep)[14])
            hr = set_mute(ep, target, None)
            if hr != 0:
                raise OSError(f"SetMute failed: {hr:#x}")
            level = ctypes.c_float(0.0)
            get_vol = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_float)
            )(self._vtbl(ep)[9])
            get_vol(ep, ctypes.byref(level))
            return clamp_int(level.value * 100.0, 0, 100), bool(target)

        val, is_muted = self._with_endpoint(flow, _op)
        return {"available": True, "value": val, "muted": is_muted, "backend": "coreaudio-com", "message": ""}


class _SendInputMedia:
    """Native Win32 SendInput sender for global media keys."""

    def __init__(self) -> None:
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", ctypes.c_int32),
                ("dy", ctypes.c_int32),
                ("mouseData", ctypes.c_uint32),
                ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", ctypes.c_uint16),
                ("wScan", ctypes.c_uint16),
                ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class HARDWAREINPUT(ctypes.Structure):
            _fields_ = [
                ("uMsg", ctypes.c_uint32),
                ("wParamL", ctypes.c_uint16),
                ("wParamH", ctypes.c_uint16),
            ]

        class _INPUTUNION(ctypes.Union):
            _fields_ = [
                ("mi", MOUSEINPUT),
                ("ki", KEYBDINPUT),
                ("hi", HARDWAREINPUT),
            ]

        class INPUT(ctypes.Structure):
            _fields_ = [
                ("type", ctypes.c_uint32),
                ("union", _INPUTUNION),
            ]

        self._INPUT = INPUT
        self._KEYBDINPUT = KEYBDINPUT
        self._user32.SendInput.argtypes = [ctypes.c_uint32, ctypes.POINTER(INPUT), ctypes.c_int]
        self._user32.SendInput.restype = ctypes.c_uint32

    def send_vk(self, vk: int) -> bool:
        arr = (self._INPUT * 2)()
        arr[0].type = _INPUT_KEYBOARD
        arr[0].union.ki = self._KEYBDINPUT(vk, 0, _KEYEVENTF_EXTENDEDKEY, 0, 0)
        arr[1].type = _INPUT_KEYBOARD
        arr[1].union.ki = self._KEYBDINPUT(vk, 0, _KEYEVENTF_EXTENDEDKEY | _KEYEVENTF_KEYUP, 0, 0)
        sent = self._user32.SendInput(2, arr, ctypes.sizeof(self._INPUT))
        return sent == 2


class _PowerShellBrightnessWorker:
    """Persistent PowerShell stdin/stdout worker to eliminate per-gesture startup lag."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._shell: Optional[str] = shutil.which("powershell.exe") or shutil.which("pwsh.exe") or shutil.which("powershell")
        self._closed = False

    def _ensure_started(self) -> bool:
        if self._closed:
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        if not self._shell:
            return False
        kwargs: Dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = _CREATE_NO_WINDOW
        try:
            self._proc = subprocess.Popen(
                [self._shell, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _PS_BRIGHTNESS_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **kwargs,
            )
            return True
        except OSError:
            self._proc = None
            return False

    def command(self, cmd: str, fallback_val: int) -> Dict[str, Any]:
        with self._lock:
            if not self._ensure_started() or self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
                return {
                    "available": False,
                    "value": fallback_val,
                    "min": 1,
                    "max": 100,
                    "backend": "none",
                    "message": "PowerShell unavailable for WMI brightness control",
                }
            try:
                self._proc.stdin.write(cmd + "\n")
                self._proc.stdin.flush()
                line = self._proc.stdout.readline()
            except OSError as exc:
                self._terminate_locked()
                return {
                    "available": False,
                    "value": fallback_val,
                    "min": 1,
                    "max": 100,
                    "backend": "none",
                    "message": str(exc),
                }
            if not line:
                self._terminate_locked()
                return {
                    "available": False,
                    "value": fallback_val,
                    "min": 1,
                    "max": 100,
                    "backend": "none",
                    "message": "Brightness worker exited unexpectedly",
                }
            parsed = parse_ps_brightness_line(line)
            if not parsed["available"]:
                parsed["value"] = fallback_val
            return parsed

    def _terminate_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            proc = self._proc
            if proc is not None and proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
                except OSError:
                    pass
            self._terminate_locked()


class WindowsController(BaseController):
    """Native Windows controller combining Core Audio COM, SendInput, and WMI PowerShell."""

    platform_name = "windows"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_state = empty_state(self.platform_name)
        self._audio: Optional[_CoreAudioWindows] = None
        self._media: Optional[_SendInputMedia] = None
        self._brightness = _PowerShellBrightnessWorker()
        try:
            self._audio = _CoreAudioWindows()
        except OSError:
            self._audio = None
        try:
            self._media = _SendInputMedia()
        except (OSError, AttributeError):
            self._media = None

    def _safe_audio_get(self, is_mic: bool) -> Dict[str, Any]:
        key = "mic" if is_mic else "volume"
        if self._audio is None:
            return {"available": False, "value": 50, "muted": False, "backend": "none", "message": "Core Audio COM unavailable"}
        try:
            return self._audio.get(is_mic)
        except OSError as exc:
            return {"available": False, "value": self._last_state[key]["value"], "muted": self._last_state[key]["muted"], "backend": "none", "message": str(exc)}

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            prev_bl = self._last_state["brightness"]["value"]
        brightness = self._brightness.command("GET", prev_bl)
        volume = self._safe_audio_get(is_mic=False)
        mic = self._safe_audio_get(is_mic=True)
        media = {
            "available": self._media is not None,
            "status": "unknown",
            "title": "",
            "artist": "",
            "album": "",
            "player": "Windows Media Keys" if self._media is not None else "",
            "canSeek": False,
            "backend": "sendinput" if self._media is not None else "none",
            "message": "" if self._media is not None else "Win32 SendInput unavailable",
        }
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

    def set_brightness(self, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 1, 100)
        res = self._brightness.command(f"SET {val}", val)
        with self._lock:
            self._last_state["brightness"] = res
        return res

    def set_volume(self, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 0, 100)
        if self._audio is None:
            return {"available": False, "value": val, "muted": False, "backend": "none", "message": "Core Audio COM unavailable"}
        try:
            res = self._audio.set_level(is_mic=False, value=val)
        except OSError as exc:
            res = {"available": False, "value": val, "muted": False, "backend": "none", "message": str(exc)}
        with self._lock:
            self._last_state["volume"] = res
        return res

    def set_volume_mute(self, muted: Optional[bool] = None) -> Dict[str, Any]:
        if self._audio is None:
            return {"available": False, "value": 0, "muted": False, "backend": "none", "message": "Core Audio COM unavailable"}
        try:
            res = self._audio.set_mute(is_mic=False, muted=muted)
        except OSError as exc:
            res = {"available": False, "value": self._last_state["volume"]["value"], "muted": bool(muted), "backend": "none", "message": str(exc)}
        with self._lock:
            self._last_state["volume"] = res
        return res

    def set_mic(self, value: int) -> Dict[str, Any]:
        val = clamp_int(value, 0, 100)
        if self._audio is None:
            return {"available": False, "value": val, "muted": False, "backend": "none", "message": "Core Audio COM unavailable"}
        try:
            res = self._audio.set_level(is_mic=True, value=val)
        except OSError as exc:
            res = {"available": False, "value": val, "muted": False, "backend": "none", "message": str(exc)}
        with self._lock:
            self._last_state["mic"] = res
        return res

    def set_mic_mute(self, muted: Optional[bool] = None) -> Dict[str, Any]:
        if self._audio is None:
            return {"available": False, "value": 0, "muted": False, "backend": "none", "message": "Core Audio COM unavailable"}
        try:
            res = self._audio.set_mute(is_mic=True, muted=muted)
        except OSError as exc:
            res = {"available": False, "value": self._last_state["mic"]["value"], "muted": bool(muted), "backend": "none", "message": str(exc)}
        with self._lock:
            self._last_state["mic"] = res
        return res

    def media_action(self, action: str, offset_sec: float = 0.0) -> Dict[str, Any]:
        vk_map = {
            "play_pause": _VK_MEDIA_PLAY_PAUSE,
            "next": _VK_MEDIA_NEXT_TRACK,
            "previous": _VK_MEDIA_PREV_TRACK,
            "stop": _VK_MEDIA_STOP,
        }
        if action not in vk_map and action != "seek":
            raise ValueError(f"Unknown media action: {action!r}")
        ok = False
        msg = ""
        if action == "seek":
            if self._media is not None:
                vk = _VK_RIGHT if offset_sec >= 0 else _VK_LEFT
                taps = max(1, min(12, int(round(abs(offset_sec) / 5.0))))
                ok = True
                for _ in range(taps):
                    ok = self._media.send_vk(vk) and ok
                if not ok:
                    msg = "SendInput returned 0"
            else:
                msg = "Win32 SendInput unavailable"
        elif self._media is not None:
            ok = self._media.send_vk(vk_map[action])
            if not ok:
                msg = "SendInput returned 0"
        else:
            msg = "Win32 SendInput unavailable"
        state = {
            "available": self._media is not None,
            "status": "unknown",
            "title": "",
            "artist": "",
            "album": "",
            "player": "Windows Media Keys" if self._media is not None else "",
            "canSeek": self._media is not None,
            "backend": "sendinput" if self._media is not None else "none",
            "message": msg,
        }
        with self._lock:
            self._last_state["media"] = state
        return state

    def close(self) -> None:
        self._brightness.close()
