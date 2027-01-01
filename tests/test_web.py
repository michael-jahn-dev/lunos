"""
Tests for web.py - the brighter/darker page for computers that don't run Lunos.

Run from the repo root:  venv/bin/python3 -m unittest discover -s tests -t .
"""

import json
import os
import sys
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import web
from tests.test_main import FakeMonitorController, make_daemon


class TestWebControl(unittest.TestCase):
    def setUp(self):
        self.monitor = FakeMonitorController(current=20)
        self.daemon = make_daemon(self.monitor)
        self.server = web.serve(self.daemon, 0, poll_interval=0.02)
        self.assertIsNotNone(self.server)
        self.addCleanup(self._stop)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()

    def request(self, path, method="GET", headers=None):
        request = urllib.request.Request(self.base + path, method=method, headers=headers or {})
        try:
            with self.opener.open(request, timeout=5) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def read_lux(self, lux=20.0):
        self.daemon._drain_commands()
        self.daemon.handle_reading(lux)

    def test_page_offers_every_action(self):
        status, body = self.request("/")
        self.assertEqual(status, 200)
        for path in web.ACTIONS:
            self.assertIn(f'data-action="{path}"', body)

    def test_state(self):
        self.daemon.handle_reading(20.0)
        self.daemon._publish_snapshot()
        status, body = self.request("/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["state"]["brightness_pct"], 20)

    def test_steps_and_automatic_reach_the_monitor(self):
        self.assertEqual(self.request("/brighter", "POST")[0], 200)
        self.read_lux()
        self.request("/darker", "POST")
        self.request("/darker", "POST")
        self.read_lux()
        self.request("/auto", "POST")
        self.read_lux()
        self.assertEqual(self.monitor.writes, [25, 15, 20])

    def test_get_never_changes_anything(self):
        # Link previews and prefetching send GET requests.
        self.assertEqual(self.request("/brighter")[0], 404)
        self.read_lux()
        self.assertEqual(self.monitor.writes, [])

    def test_other_control_commands_are_not_reachable(self):
        for path in ("/restart", "/set_config", "/pause"):
            self.assertEqual(self.request(path, "POST")[0], 404)

    def test_cross_site_post_is_refused(self):
        status, _ = self.request("/brighter", "POST", {"Origin": "http://example.com"})
        self.assertEqual(status, 403)
        status, _ = self.request("/brighter", "POST", {"Origin": self.base})
        self.assertEqual(status, 200)

    def test_busy_port_does_not_stop_the_daemon(self):
        self.assertIsNone(web.serve(self.daemon, self.server.server_address[1]))


if __name__ == "__main__":
    unittest.main()
