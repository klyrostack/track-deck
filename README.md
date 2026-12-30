# TrackDeck

Cross-platform (**Linux**, **macOS**, **Windows**) physical trackpad edge/zone controller with on-screen notifications and a minimal local web interface. Zero external dependencies (Python 3.9+ stdlib only).

## Trackpad Zones (1 Finger)

| Zone | Area | Gesture | Action |
| --- | --- | --- | --- |
| **Left edge** | `x <= 9.5%`, `24% <= y <= 80%` | Slide up / down | Brightness |
| **Right edge** | `x >= 90.5%`, `24% <= y <= 80%` | Slide up / down | Volume |
| **Top strip** | `10%–90%` width, `y <= 18%` | Tap 5 buttons | `Prev` · `-10s` · `Play/Pause` · `+10s` · `Next` |
| **Top strip** | `10%–90%` width, `y <= 18%` | Drag left / right | Seek `-5s / +5s` (or `10s`) |
| **Bottom-center** | `38% <= x <= 62%`, `y >= 87%` | Tap or press | Microphone mute toggle |

Bottom corners are intentionally unmapped to avoid palm/thumb accidental touches. Normal cursor motion and multi-touch gestures (2/3/4 fingers) pass through untouched. Edge slides require a deliberate vertical stroke (`>= 6.5%` pad height with strong vertical dominance) before locking.

## Usage

```bash
python3 run.py --check   # inspect detected backends and trackpad
python3 run.py           # start trackpad daemon, OSD, and web UI
```

On Windows, use `python run.py` or `py run.py`.

### One-Time Trackpad Permissions
- **Linux (X11 / Wayland):** `sudo usermod -aG input $USER`, then log out and back in once.
- **Linux standalone YouTube Next/Prev (optional, for non-playlist videos):**
  ```bash
  echo 'KERNEL=="uinput", GROUP="input", MODE="0660"' | sudo tee /etc/udev/rules.d/80-trackdeck-uinput.rules
  sudo udevadm control --reload-rules && sudo udevadm trigger
  ```
  Allows TrackDeck to send `Shift+N` / `Shift+P` when a browser video has no playlist queue.
- **macOS:** Enable **Input Monitoring** for Terminal in *System Settings → Privacy & Security*.
- **Windows:** Works out of the box on Windows Precision Touchpads (keep NumberPad off if present).

### Flags
`--port 8765` · `--host 127.0.0.1` · `--no-open` · `--no-touchpad` · `--no-osd` · `--demo` · `--check`

## Backends

| Feature | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Brightness | sysfs → `brightnessctl` → GNOME → KDE → logind → `light` → `xbacklight` | `DisplayServices` → `brightness` CLI | Persistent PowerShell WMI |
| Audio / Mic | `wpctl` → `pactl` → `amixer` | `osascript` | Core Audio COM (`ctypes`) |
| Media / Seek | `python-dbus` MPRIS (`Seek` → `SetPosition`) → `playerctl` → `busctl` → `gdbus` | `nowplaying-cli` → `osascript` | `SendInput` media & arrow keys |
| Trackpad | `evdev` (`ABS_MT_*`) | `MultitouchSupport.framework` | Raw Input HID PTP (`0x0D / 0x05`) |
| OSD | `python-dbus` Freedesktop Notifications → `notify-send` | `osascript` notification | Layered click-through Win32 HUD |

## Tests

```bash
python3 -m unittest discover -s tests -v
```
