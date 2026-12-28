#!/usr/bin/env python3
"""A stand-in for the ESP32 sensor: endless SSE stream with a constant lux value.

    python3 tests/fake_sensor.py 8099     # then set sensor_url to http://127.0.0.1:8099/events
"""

from __future__ import annotations

import http.server
import sys
import threading
import time


class FakeSensorHandler(http.server.BaseHTTPRequestHandler):
    lux = 500.0
    interval_seconds = 0.02

    def do_GET(self):  # noqa: N802 (http.server naming)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            while True:
                self.wfile.write(
                    b'event: state\ndata: {"id":"sensor-ambient_light","value":%.1f}\n\n' % self.lux
                )
                self.wfile.flush()
                time.sleep(self.interval_seconds)
        except OSError:
            pass  # client hung up

    def log_message(self, *args):
        pass


def start(port: int = 0) -> http.server.ThreadingHTTPServer:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), FakeSensorHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    FakeSensorHandler.interval_seconds = 1.0
    start(int(sys.argv[1]))
    threading.Event().wait()
