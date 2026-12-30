"""Low-latency local HTTP/1.1 keep-alive + SSE server with per-channel coalescing,
physical trackpad edge/zone gesture integration, and native on-screen display (OSD).
"""
from __future__ import annotations

import hmac
import json
import queue
import secrets
import socket
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set, Tuple
from urllib.parse import urlparse

from .controller import BaseController, clamp_int
from .gestures import TrackpadAction
from .osd import OSDManager
from .touchpad import NullTouchpadMonitor, create_touchpad_monitor

_MAX_BODY_BYTES = 4096
_POLL_INTERVAL_SEC = 1.5
_SSE_HEARTBEAT_SEC = 15.0
_STALE_GUARD_SEC = 0.85
_STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"
_VALID_CONTINUOUS = ("brightness", "volume", "mic")
_VALID_MEDIA_ACTIONS = ("play_pause", "next", "previous", "stop", "seek")


def _state_signature(state: Dict[str, Any]) -> str:
    """Serialize state without volatile timestamp for change-only SSE pushes."""
    stripped = {k: v for k, v in state.items() if k != "timestamp"}
    return json.dumps(stripped, sort_keys=True, separators=(",", ":"))


class StateHub:
    """Coordinates coalesced non-blocking writes, OSD popups, touchpad & SSE."""

    def __init__(
        self,
        controller: BaseController,
        poll_interval: float = _POLL_INTERVAL_SEC,
        enable_touchpad: bool = False,
        enable_osd: bool = False,
    ) -> None:
        self.controller = controller
        self.poll_interval = poll_interval
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._subscribers: Set[queue.Queue[Optional[str]]] = set()
        self._osd = OSDManager(enabled=enable_osd)

        initial = controller.get_state()
        self._touchpad_cfg: Dict[str, Any] = {
            "enabled": bool(enable_touchpad),
            "invertEdges": False,
            "sensitivity": 165.0,
            "seekStep": 5,
            "osdEnabled": bool(enable_osd),
        }
        self._touchpad_telemetry: Dict[str, Any] = {"finger": None, "lastAction": ""}
        self._touchpad_monitor: Any = NullTouchpadMonitor()
        if enable_touchpad:
            self._touchpad_monitor = create_touchpad_monitor(
                on_action=self._on_touchpad_action,
                get_level=self._get_level_fast,
                on_telemetry=self._on_touchpad_telemetry,
                enabled=True,
            )
            self._touchpad_monitor.start()
        initial["touchpad"] = self._build_touchpad_state_locked()

        self._state: Dict[str, Any] = initial
        self._last_sig: str = _state_signature(initial)

        self._pending: Dict[str, Optional[int]] = {ch: None for ch in _VALID_CONTINUOUS}
        self._in_flight: Dict[str, bool] = {ch: False for ch in _VALID_CONTINUOUS}
        self._last_write_ts: Dict[str, float] = {ch: 0.0 for ch in _VALID_CONTINUOUS}
        self._conds: Dict[str, threading.Condition] = {
            ch: threading.Condition() for ch in _VALID_CONTINUOUS
        }
        self._workers = [
            threading.Thread(target=self._channel_worker, args=(ch,), name=f"td-{ch}", daemon=True)
            for ch in _VALID_CONTINUOUS
        ]
        self._poller = threading.Thread(target=self._poll_loop, name="td-poller", daemon=True)
        for t in self._workers:
            t.start()
        self._poller.start()

    def _build_touchpad_state_locked(self) -> Dict[str, Any]:
        st = self._touchpad_monitor.status()
        st["enabled"] = self._touchpad_cfg["enabled"]
        st["invertEdges"] = self._touchpad_cfg["invertEdges"]
        st["sensitivity"] = self._touchpad_cfg["sensitivity"]
        st["seekStep"] = self._touchpad_cfg["seekStep"]
        st["osdEnabled"] = self._touchpad_cfg["osdEnabled"]
        st["finger"] = self._touchpad_telemetry["finger"]
        st["lastAction"] = self._touchpad_telemetry["lastAction"]
        return st

    def _get_level_fast(self, control: str) -> float:
        with self._lock:
            return float(self._state.get(control, {}).get("value", 50))

    def _on_touchpad_action(self, action: TrackpadAction) -> None:
        if action.kind in ("brightness", "volume"):
            self.enqueue_level(action.kind, action.value, show_osd=True)
            with self._lock:
                self._state["timestamp"] = time.time()
                self._state["touchpad"] = self._build_touchpad_state_locked()
                snapshot = json.loads(json.dumps(self._state))
            self._broadcast(snapshot)
            return
        if action.kind == "media":
            threading.Thread(
                target=self._safe_media_from_pad, args=(str(action.value), action.label), daemon=True
            ).start()
            return
        if action.kind == "media_seek":
            threading.Thread(
                target=self._safe_seek_from_pad, args=(float(action.value), action.label), daemon=True
            ).start()
            return
        if action.kind == "mic_mute":
            threading.Thread(target=self._safe_mic_toggle_from_pad, daemon=True).start()
            return

    def _safe_media_from_pad(self, media_action: str, label: str) -> None:
        try:
            res = self.run_media_action(media_action, 0.0, show_osd=True)
            detail = res.get("message") or res.get("player") or "none"
            print(f"  [pad] {label} -> {res.get('status', '?')} ({detail})", flush=True)
        except Exception as exc:
            print(f"  [pad] {label} failed: {exc}", file=sys.stderr, flush=True)
            self._osd.show_event("pause", "Media Error", str(exc))

    def _safe_seek_from_pad(self, offset_sec: float, label: str) -> None:
        try:
            res = self.run_media_action("seek", offset_sec, show_osd=False)
            if not res.get("available"):
                msg = res.get("message") or "No active media player"
                self._osd.show_event("seek_fwd" if offset_sec >= 0 else "seek_back", "No Media Player", msg)
                print(f"  [pad] {label} -> {msg}", flush=True)
            elif res.get("message"):
                self._osd.show_event("seek_fwd" if offset_sec >= 0 else "seek_back", label, res["message"])
                print(f"  [pad] {label} -> {res['message']}", flush=True)
            else:
                icon_kind = "seek_fwd" if offset_sec >= 0 else "seek_back"
                detail = res.get("title") or res.get("player") or ""
                self._osd.show_event(icon_kind, label, detail)
                print(f"  [pad] {label} ({res.get('player', '')})", flush=True)
        except Exception as exc:
            print(f"  [pad] {label} failed: {exc}", file=sys.stderr, flush=True)

    def _safe_mic_toggle_from_pad(self) -> None:
        try:
            res = self.set_mute("mic", None, show_osd=True)
            state_txt = "Muted" if res.get("muted") else "Live"
            print(f"  [pad] Microphone -> {state_txt}", flush=True)
        except Exception as exc:
            print(f"  [pad] Mic toggle failed: {exc}", file=sys.stderr, flush=True)

    def _on_touchpad_telemetry(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            self._touchpad_telemetry = payload
            self._state["touchpad"] = self._build_touchpad_state_locked()
            sig = _state_signature(self._state)
            changed = sig != self._last_sig
            self._last_sig = sig
            snapshot = json.loads(json.dumps(self._state)) if changed else None
        if snapshot is not None:
            self._broadcast(snapshot)

    def configure_touchpad(self, options: Dict[str, Any]) -> Dict[str, Any]:
        engine = getattr(self._touchpad_monitor, "_engine", None)
        with self._lock:
            if "enabled" in options:
                if not isinstance(options["enabled"], bool):
                    raise ValueError("'enabled' must be a boolean")
                self._touchpad_cfg["enabled"] = options["enabled"]
                if engine is not None:
                    engine.config.enabled = options["enabled"]
            if "invertEdges" in options:
                if not isinstance(options["invertEdges"], bool):
                    raise ValueError("'invertEdges' must be a boolean")
                self._touchpad_cfg["invertEdges"] = options["invertEdges"]
                if engine is not None:
                    engine.config.invert_edges = options["invertEdges"]
            if "sensitivity" in options:
                sens = float(clamp_int(options["sensitivity"], 60, 260))
                self._touchpad_cfg["sensitivity"] = sens
                if engine is not None:
                    engine.config.brightness_sensitivity = sens
                    engine.config.volume_sensitivity = sens
            if "seekStep" in options:
                step = clamp_int(options["seekStep"], 2, 30)
                self._touchpad_cfg["seekStep"] = step
                if engine is not None:
                    engine.config.seek_step_sec = step
            if "osdEnabled" in options:
                if not isinstance(options["osdEnabled"], bool):
                    raise ValueError("'osdEnabled' must be a boolean")
                self._touchpad_cfg["osdEnabled"] = options["osdEnabled"]
                self._osd.set_enabled(options["osdEnabled"])
            tp = self._build_touchpad_state_locked()
            self._state["touchpad"] = tp
            self._last_sig = _state_signature(self._state)
            snapshot = json.loads(json.dumps(self._state))
        self._broadcast(snapshot)
        return tp

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._state["touchpad"] = self._build_touchpad_state_locked()
            return json.loads(json.dumps(self._state))

    def touchpad_status(self) -> Dict[str, Any]:
        with self._lock:
            return self._build_touchpad_state_locked()

    def refresh_now(self) -> Dict[str, Any]:
        fresh = self.controller.get_state()
        with self._lock:
            fresh["touchpad"] = self._build_touchpad_state_locked()
            self._state = fresh
            sig = _state_signature(fresh)
            changed = sig != self._last_sig
            self._last_sig = sig
        if changed:
            self._broadcast(fresh)
        return fresh

    def enqueue_level(self, control: str, raw_value: Any, show_osd: bool = True) -> int:
        if control not in _VALID_CONTINUOUS:
            raise ValueError(f"Unsupported control: {control!r}")
        low = 1 if control == "brightness" else 0
        val = clamp_int(raw_value, low, 100)
        cond = self._conds[control]
        with self._lock:
            self._last_write_ts[control] = time.monotonic()
            self._state[control]["value"] = val
            muted = bool(self._state[control].get("muted", False)) if control != "brightness" else False
        with cond:
            self._pending[control] = val
            cond.notify()
        if show_osd:
            labels = {"brightness": "Brightness", "volume": "Volume", "mic": "Microphone"}
            self._osd.show_level(control, labels[control], val, muted=muted)
        return val

    def set_mute(self, control: str, muted: Optional[bool], show_osd: bool = True) -> Dict[str, Any]:
        if control not in ("volume", "mic"):
            raise ValueError(f"Unsupported mute control: {control!r}")
        with self._lock:
            self._last_write_ts[control] = time.monotonic()
        if control == "volume":
            result = self.controller.set_volume_mute(muted)
        else:
            result = self.controller.set_mic_mute(muted)
        self._apply_channel_update(control, result)
        if show_osd:
            is_muted = bool(result.get("muted", False))
            if control == "mic":
                title = "Microphone Muted" if is_muted else "Microphone Live"
                self._osd.show_event("mic", title, f"Input {result.get('value', 0)}%" if not is_muted else "Mic is off", muted=is_muted)
            else:
                if is_muted:
                    self._osd.show_level("volume", "Audio Muted", 0, muted=True)
                else:
                    self._osd.show_level("volume", "Volume", int(result.get("value", 0)), muted=False)
        return result

    def run_media_action(self, action: str, offset_sec: float = 0.0, show_osd: bool = True) -> Dict[str, Any]:
        if action not in _VALID_MEDIA_ACTIONS:
            raise ValueError(f"Unknown media action: {action!r}")
        try:
            offset = float(offset_sec)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid seek offset: {offset_sec!r}") from exc
        if offset != offset or offset in (float("inf"), float("-inf")):
            raise ValueError("Seek offset must be finite")
        offset = max(-3600.0, min(3600.0, offset))
        result = self.controller.media_action(action, offset)
        self._apply_channel_update("media", result)
        if show_osd:
            title_meta = result.get("title") or result.get("player") or ""
            if not result.get("available"):
                self._osd.show_event("pause", "No Media Player", result.get("message") or "Open YouTube, Spotify, or VLC")
            elif action == "play_pause":
                is_playing = result.get("status") == "playing"
                self._osd.show_event("play" if is_playing else "pause", "Playing" if is_playing else "Paused", title_meta)
            elif action == "next":
                detail = result.get("message") or title_meta
                self._osd.show_event("next", "Next Track" if not result.get("message") else result["message"], "" if result.get("message") else detail)
            elif action == "previous":
                detail = result.get("message") or title_meta
                self._osd.show_event("previous", "Previous Track" if not result.get("message") else result["message"], "" if result.get("message") else detail)
            elif action == "stop":
                self._osd.show_event("pause", "Stopped", title_meta)
            elif action == "seek":
                sign = "+" if offset >= 0 else ""
                icon = "seek_fwd" if offset >= 0 else "seek_back"
                detail = result.get("message") or title_meta
                self._osd.show_event(icon, f"Seek {sign}{int(round(offset))}s", detail)
        return result

    def subscribe(self) -> queue.Queue[Optional[str]]:
        q: queue.Queue[Optional[str]] = queue.Queue(maxsize=16)
        with self._lock:
            self._state["touchpad"] = self._build_touchpad_state_locked()
            self._subscribers.add(q)
            payload = json.dumps(self._state, separators=(",", ":"))
        q.put_nowait(payload)
        return q

    def unsubscribe(self, q: queue.Queue[Optional[str]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _apply_channel_update(self, channel: str, data: Dict[str, Any]) -> None:
        with self._lock:
            self._state[channel] = data
            self._state["touchpad"] = self._build_touchpad_state_locked()
            self._state["timestamp"] = time.time()
            sig = _state_signature(self._state)
            changed = sig != self._last_sig
            self._last_sig = sig
            snapshot = json.loads(json.dumps(self._state)) if changed else None
        if snapshot is not None:
            self._broadcast(snapshot)

    def _broadcast(self, state: Dict[str, Any]) -> None:
        payload = json.dumps(state, separators=(",", ":"))
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    pass

    def _channel_worker(self, channel: str) -> None:
        cond = self._conds[channel]
        setter: Callable[[int], Dict[str, Any]] = getattr(self.controller, f"set_{channel}")
        while not self._stop_event.is_set():
            with cond:
                while self._pending[channel] is None and not self._stop_event.is_set():
                    cond.wait(timeout=0.5)
                if self._stop_event.is_set():
                    break
                target = self._pending[channel]
                self._pending[channel] = None
            if target is None:
                continue
            with self._lock:
                self._in_flight[channel] = True
            try:
                result = setter(target)
                with self._lock:
                    self._last_write_ts[channel] = time.monotonic()
                    self._in_flight[channel] = False
                    has_newer = self._pending[channel] is not None
                if not has_newer:
                    self._apply_channel_update(channel, result)
            except Exception as exc:
                print(f"  [{channel}] error: {exc}", file=sys.stderr, flush=True)
                with self._lock:
                    self._in_flight[channel] = False

    def _poll_loop(self) -> None:
        while not self._stop_event.wait(self.poll_interval):
            with self._lock:
                has_clients = bool(self._subscribers)
            if not has_clients:
                continue
            fresh = self.controller.get_state()
            now = time.monotonic()
            with self._lock:
                for ch in _VALID_CONTINUOUS:
                    busy = self._in_flight[ch] or (self._pending[ch] is not None)
                    recent = (now - self._last_write_ts[ch]) < _STALE_GUARD_SEC
                    if busy or recent:
                        fresh[ch] = self._state[ch]
                fresh["touchpad"] = self._build_touchpad_state_locked()
                self._state = fresh
                sig = _state_signature(fresh)
                changed = sig != self._last_sig
                self._last_sig = sig
                snapshot = json.loads(json.dumps(fresh)) if changed else None
            if snapshot is not None:
                self._broadcast(snapshot)

    def close(self) -> None:
        self._stop_event.set()
        self._touchpad_monitor.close()
        self._osd.close()
        for ch in _VALID_CONTINUOUS:
            cond = self._conds[ch]
            with cond:
                cond.notify_all()
        with self._lock:
            subs = list(self._subscribers)
            self._subscribers.clear()
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass
        for t in self._workers:
            t.join(timeout=1.0)
        self._poller.join(timeout=1.0)


class TrackDeckHTTPServer(ThreadingHTTPServer):
    """HTTP/1.1 multi-threaded loopback server with TCP_NODELAY and graceful shutdown."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        controller: BaseController,
        poll_interval: float = _POLL_INTERVAL_SEC,
        enable_touchpad: bool = False,
        enable_osd: bool = False,
    ) -> None:
        self.hub = StateHub(
            controller,
            poll_interval=poll_interval,
            enable_touchpad=enable_touchpad,
            enable_osd=enable_osd,
        )
        self.token = secrets.token_urlsafe(24)
        self.stop_event = threading.Event()
        self._html_template = _STATIC_INDEX.read_text(encoding="utf-8")
        super().__init__(server_address, _make_handler(self))
        self.bound_host, self.bound_port = self.server_address[0], self.server_address[1]
        self._allowed_hosts = {
            f"127.0.0.1:{self.bound_port}",
            f"localhost:{self.bound_port}",
            f"[::1]:{self.bound_port}",
            f"{self.bound_host}:{self.bound_port}",
            "127.0.0.1",
            "localhost",
            self.bound_host,
        }

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    def close_all(self) -> None:
        self.stop_event.set()
        self.hub.close()
        self.server_close()
        self.hub.controller.close()


def _make_handler(deck: TrackDeckHTTPServer):
    class TrackDeckHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            try:
                self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            super().setup()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _host_allowed(self) -> bool:
            if deck.bound_host in ("0.0.0.0", "::"):
                return True
            host = (self.headers.get("Host") or "").strip().lower()
            return not host or host in deck._allowed_hosts

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: Optional[Dict[str, str]] = None,
            close: bool = False,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _send_json(self, status: int, payload: Dict[str, Any], close: bool = False) -> None:
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8", close=close)

        def _require_token(self) -> bool:
            supplied = self.headers.get("X-TrackDeck-Token") or ""
            if not hmac.compare_digest(supplied, deck.token):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Invalid or missing session token"}, close=True)
                return False
            return True

        def _read_json_body(self) -> Optional[Dict[str, Any]]:
            length_raw = self.headers.get("Content-Length") or "0"
            try:
                length = int(length_raw)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length"}, close=True)
                return None
            if length < 0 or length > _MAX_BODY_BYTES:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "Request body too large"}, close=True)
                return None
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Malformed JSON"})
                return None
            if not isinstance(data, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON body must be an object"})
                return None
            return data

        def do_GET(self) -> None:
            if not self._host_allowed():
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Disallowed Host header"}, close=True)
                return
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                html = deck._html_template.replace("__TRACKDECK_TOKEN__", deck.token)
                csp = (
                    "default-src 'self'; "
                    "script-src 'unsafe-inline'; "
                    "style-src 'unsafe-inline'; "
                    "connect-src 'self'; "
                    "img-src 'self' data:; "
                    "base-uri 'none'; "
                    "frame-ancestors 'none'"
                )
                self._send_bytes(
                    HTTPStatus.OK,
                    html.encode("utf-8"),
                    "text/html; charset=utf-8",
                    {"Content-Security-Policy": csp},
                )
                return
            if path == "/favicon.ico":
                self._send_bytes(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
                return
            if path == "/api/state":
                self._send_json(HTTPStatus.OK, deck.hub.snapshot())
                return
            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "platform": deck.hub.controller.platform_name})
                return
            if path == "/api/events":
                self._handle_sse()
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def _handle_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True

            sub = deck.hub.subscribe()
            try:
                self.wfile.write(b"retry: 1500\n\n")
                self.wfile.flush()
                while not deck.stop_event.is_set():
                    try:
                        msg = sub.get(timeout=_SSE_HEARTBEAT_SEC)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    if msg is None:
                        break
                    self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                deck.hub.unsubscribe(sub)

        def do_POST(self) -> None:
            if not self._host_allowed():
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Disallowed Host header"}, close=True)
                return
            if not self._require_token():
                return
            path = urlparse(self.path).path
            body = self._read_json_body()
            if body is None:
                return
            try:
                if path == "/api/set":
                    control = body.get("control")
                    if not isinstance(control, str):
                        raise ValueError("Missing string 'control'")
                    val = deck.hub.enqueue_level(control, body.get("value"))
                    self._send_json(HTTPStatus.OK, {"ok": True, "control": control, "value": val})
                    return
                if path == "/api/mute":
                    control = body.get("control")
                    if not isinstance(control, str):
                        raise ValueError("Missing string 'control'")
                    muted = body.get("muted")
                    if muted is not None and not isinstance(muted, bool):
                        raise ValueError("'muted' must be a boolean or null")
                    result = deck.hub.set_mute(control, muted)
                    self._send_json(HTTPStatus.OK, {"ok": True, "control": control, "state": result})
                    return
                if path == "/api/media":
                    action = body.get("action")
                    if not isinstance(action, str):
                        raise ValueError("Missing string 'action'")
                    offset = body.get("offset", 0.0)
                    result = deck.hub.run_media_action(action, offset)
                    self._send_json(HTTPStatus.OK, {"ok": True, "action": action, "state": result})
                    return
                if path == "/api/touchpad":
                    tp = deck.hub.configure_touchpad(body)
                    self._send_json(HTTPStatus.OK, {"ok": True, "touchpad": tp})
                    return
                if path == "/api/refresh":
                    state = deck.hub.refresh_now()
                    self._send_json(HTTPStatus.OK, {"ok": True, "state": state})
                    return
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    return TrackDeckHandler
