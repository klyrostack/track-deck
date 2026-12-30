"""CLI entry point for TrackDeck (`python3 -m trackdeck` or `trackdeck`)."""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import webbrowser
from typing import List, Optional

from . import __version__
from .controller import create_controller
from .server import TrackDeckHTTPServer
from .touchpad import create_touchpad_monitor


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trackdeck",
        description="Zero-lag physical trackpad edge/zone controller + on-screen display + web blueprint.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Preferred port (default: 8765, 0 = auto)")
    parser.add_argument("--no-open", action="store_true", help="Do not open a browser tab automatically")
    parser.add_argument("--no-touchpad", action="store_true", help="Disable global raw physical trackpad listener")
    parser.add_argument("--no-osd", action="store_true", help="Disable on-screen OSD notifications")
    parser.add_argument("--demo", action="store_true", help="Run with simulated controls (no OS changes)")
    parser.add_argument("--check", action="store_true", help="Print detected OS & touchpad backends and exit")
    parser.add_argument("--version", action="version", version=f"trackdeck {__version__}")
    return parser


def _print_banner(url: str, diag: dict, tp: dict, demo: bool, osd_on: bool) -> None:
    mode = "DEMO (simulated)" if demo else diag["platform"].upper()
    print()
    print(f"  TrackDeck v{__version__}  [{mode}]")
    print(f"  Open: {url}")
    print("  ----------------------------------------------------")
    for key, label in (
        ("brightness", "Brightness"),
        ("volume", "Volume    "),
        ("mic", "Microphone"),
        ("media", "Media     "),
    ):
        item = diag[key]
        status = "OK " if item["available"] else "N/A"
        backend = item["backend"]
        extra = f"  ({item['message']})" if (item["message"] and not item["available"]) else ""
        print(f"  [{status}] {label}  via {backend}{extra}")
    tp_ok = "OK " if tp.get("active") else "N/A"
    tp_dev = tp.get("device") or tp.get("status", "none")
    tp_extra = f"  ({tp['message']})" if (tp.get("message") and not tp.get("active")) else ""
    print(f"  [{tp_ok}] Touchpad    {tp_dev}{tp_extra}")
    print(f"  [{'OK ' if osd_on else 'OFF'}] OSD Popups  {'enabled' if osd_on else 'disabled'}")
    print("  ----------------------------------------------------")
    print("  Trackpad Zones (1 finger):")
    print("    Left edge     slide up/down             -> Brightness")
    print("    Right edge    slide up/down             -> Volume")
    print("    Top strip     Prev | -10 | Play | +10 | Next")
    print("    Top strip     drag L <-> R              -> Seek -/+5s (or 10s)")
    print("    Bottom center tap/press                 -> Mic Mute / Live")
    print("  Press Ctrl+C to stop.\n", flush=True)


def _create_server(host: str, port: int, controller, enable_touchpad: bool, enable_osd: bool) -> TrackDeckHTTPServer:
    try:
        return TrackDeckHTTPServer(
            (host, port),
            controller,
            enable_touchpad=enable_touchpad,
            enable_osd=enable_osd,
        )
    except OSError:
        if port == 0:
            raise
        return TrackDeckHTTPServer(
            (host, 0),
            controller,
            enable_touchpad=enable_touchpad,
            enable_osd=enable_osd,
        )


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.port < 0 or args.port > 65535:
        print("Error: --port must be between 0 and 65535", file=sys.stderr)
        return 2

    controller = create_controller(demo=args.demo)
    enable_tp = (not args.no_touchpad) and (not args.demo)
    enable_osd = (not args.no_osd) and (not args.demo)

    if args.check:
        tp_mon = create_touchpad_monitor(
            on_action=lambda _: None,
            get_level=lambda _: 50.0,
            enabled=enable_tp,
        )
        try:
            report = controller.diagnostics()
            report["touchpad"] = tp_mon.start()
            print(json.dumps(report, indent=2))
        finally:
            tp_mon.close()
            controller.close()
        return 0

    server = _create_server(args.host, args.port, controller, enable_touchpad=enable_tp, enable_osd=enable_osd)
    display_host = "127.0.0.1" if server.bound_host in ("0.0.0.0", "") else server.bound_host
    url = f"http://{display_host}:{server.bound_port}"
    diag = controller.diagnostics()
    tp = server.hub.touchpad_status()
    _print_banner(url, diag, tp, demo=args.demo, osd_on=enable_osd)

    def _shutdown(signum, frame) -> None:
        server.stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except (OSError, ValueError):
                pass

    if not args.no_open:
        threading.Timer(0.15, lambda: webbrowser.open(url, new=2)).start()

    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.close_all()
        print("TrackDeck stopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
