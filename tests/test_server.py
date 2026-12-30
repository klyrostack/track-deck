"""End-to-end HTTP/SSE, security, and coalescing tests for TrackDeck server."""
from __future__ import annotations

import http.client
import json
import re
import threading
import time
import unittest

from trackdeck.controller import DemoController
from trackdeck.server import StateHub, TrackDeckHTTPServer


class _RecordingDemoController(DemoController):
    """DemoController that records every brightness write and simulates OS latency."""

    def __init__(self, delay_sec: float = 0.03) -> None:
        super().__init__()
        self.delay_sec = delay_sec
        self.brightness_writes = []

    def set_brightness(self, value: int):
        time.sleep(self.delay_sec)
        self.brightness_writes.append(value)
        return super().set_brightness(value)


class TestCoalescingHub(unittest.TestCase):
    def test_burst_coalesces_to_latest_value(self) -> None:
        ctrl = _RecordingDemoController(delay_sec=0.04)
        hub = StateHub(ctrl, poll_interval=10.0)
        try:
            for val in range(10, 95):
                hub.enqueue_level("brightness", val)
            deadline = time.time() + 1.5
            while (not ctrl.brightness_writes or ctrl.brightness_writes[-1] != 94) and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(ctrl.brightness_writes[-1], 94)
            self.assertLess(len(ctrl.brightness_writes), 10)
            self.assertEqual(hub.snapshot()["brightness"]["value"], 94)
        finally:
            hub.close()


class TestTrackDeckHTTPServer(unittest.TestCase):
    def setUp(self) -> None:
        self.ctrl = DemoController()
        self.server = TrackDeckHTTPServer(("127.0.0.1", 0), self.ctrl, poll_interval=0.25)
        self.port = self.server.bound_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.close_all()
        self.thread.join(timeout=2.0)

    def _conn(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=3.0)

    def _get_token(self) -> str:
        conn = self._conn()
        try:
            conn.request("GET", "/")
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("Content-Security-Policy", resp.headers)
            m = re.search(r'const TOKEN = "([^"]+)";', body)
            self.assertIsNotNone(m)
            return m.group(1)
        finally:
            conn.close()

    def test_index_health_state_and_keepalive(self) -> None:
        token = self._get_token()
        conn = self._conn()
        try:
            conn.request("GET", "/api/health")
            r1 = conn.getresponse()
            self.assertEqual(r1.status, 200)
            self.assertTrue(json.loads(r1.read())["ok"])

            # Reuse the same HTTP/1.1 connection
            conn.request("GET", "/api/state")
            r2 = conn.getresponse()
            self.assertEqual(r2.status, 200)
            state = json.loads(r2.read())
            self.assertEqual(state["platform"], "demo")

            headers = {"Content-Type": "application/json", "X-TrackDeck-Token": token}
            conn.request("POST", "/api/set", json.dumps({"control": "volume", "value": 81}), headers)
            r3 = conn.getresponse()
            self.assertEqual(r3.status, 200)
            self.assertEqual(json.loads(r3.read())["value"], 81)

            conn.request("POST", "/api/mute", json.dumps({"control": "mic", "muted": True}), headers)
            r4 = conn.getresponse()
            self.assertEqual(r4.status, 200)
            self.assertTrue(json.loads(r4.read())["state"]["muted"])

            conn.request("POST", "/api/media", json.dumps({"action": "next"}), headers)
            r5 = conn.getresponse()
            self.assertEqual(r5.status, 200)
            self.assertEqual(json.loads(r5.read())["state"]["title"], "Rain on Glass")

            conn.request("POST", "/api/touchpad", json.dumps({"invertEdges": True, "sensitivity": 160, "seekStep": 10, "osdEnabled": False}), headers)
            r6 = conn.getresponse()
            self.assertEqual(r6.status, 200)
            tp = json.loads(r6.read())["touchpad"]
            self.assertTrue(tp["invertEdges"])
            self.assertEqual(tp["sensitivity"], 160.0)
            self.assertEqual(tp["seekStep"], 10)
            self.assertFalse(tp["osdEnabled"])
        finally:
            conn.close()

    def test_security_rejections(self) -> None:
        token = self._get_token()
        conn = self._conn()
        try:
            # Missing CSRF token
            conn.request("POST", "/api/set", '{"control":"volume","value":50}', {"Content-Type": "application/json"})
            self.assertEqual(conn.getresponse().status, 403)
            conn.close()

            conn = self._conn()
            # Host header rebinding protection
            conn.request("GET", "/api/state", headers={"Host": "evil.example:9999"})
            self.assertEqual(conn.getresponse().status, 403)
            conn.close()

            conn = self._conn()
            # Reject bool as numeric value
            conn.request(
                "POST",
                "/api/set",
                '{"control":"volume","value":true}',
                {"Content-Type": "application/json", "X-TrackDeck-Token": token},
            )
            self.assertEqual(conn.getresponse().status, 400)
            conn.close()

            conn = self._conn()
            # Reject oversized body
            conn.request(
                "POST",
                "/api/set",
                "x" * 5000,
                {"Content-Type": "application/json", "X-TrackDeck-Token": token},
            )
            self.assertEqual(conn.getresponse().status, 413)
        finally:
            conn.close()

    def test_sse_stream_pushes_updates(self) -> None:
        token = self._get_token()
        sse = self._conn()
        try:
            sse.request("GET", "/api/events")
            resp = sse.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))

            # Read retry + initial snapshot
            initial_data = None
            for _ in range(10):
                line = resp.fp.readline().decode("utf-8")
                if line.startswith("data: "):
                    initial_data = json.loads(line[6:])
                    break
            self.assertIsNotNone(initial_data)

            # Trigger an update and verify SSE pushes it live
            api = self._conn()
            api.request(
                "POST",
                "/api/mute",
                json.dumps({"control": "volume", "muted": True}),
                {"Content-Type": "application/json", "X-TrackDeck-Token": token},
            )
            api.getresponse().read()
            api.close()

            pushed = None
            for _ in range(10):
                line = resp.fp.readline().decode("utf-8")
                if line.startswith("data: "):
                    pushed = json.loads(line[6:])
                    break
            self.assertIsNotNone(pushed)
            self.assertTrue(pushed["volume"]["muted"])
        finally:
            sse.close()


if __name__ == "__main__":
    unittest.main()
