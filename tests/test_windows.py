#!/usr/bin/env python3
"""
Unit tests for the Windows port. They run on any OS: the ctypes layer
(WindowsMonitorApi) is replaced by a fake, so they do not prove that real
hardware answers. The LocalClient tests are skipped unless PySide6 is installed.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import main
import windows_monitor
from main import Config
from tests import fake_sensor
from tests.test_main import FakeMonitorController, make_daemon
from windows_monitor import PhysicalMonitor, WindowsDdcBackend

try:
    from PySide6.QtWidgets import QApplication

    import lunos_windows
    import tray
except ImportError:
    lunos_windows = None


class FakeApi:
    """Monitors as {description: [current, maximum]}; None means it never answers DDC/CI."""

    def __init__(self, **monitors):
        self.monitors = monitors
        self.open: set[str] = set()
        self.writes: list[tuple[str, int]] = []
        self.failures = 0  # how many upcoming transactions fail

    def _fails(self) -> bool:
        self.failures, failed = max(0, self.failures - 1), self.failures > 0
        return failed

    def physical_monitors(self):
        self.open |= set(self.monitors)
        return [PhysicalMonitor(name, name) for name in self.monitors]

    def read_vcp(self, handle, code):
        values = self.monitors.get(handle)
        return None if values is None or self._fails() else tuple(values)

    def write_vcp(self, handle, code, value):
        if self.monitors.get(handle) is None or self._fails():
            return False
        self.monitors[handle][0] = value
        self.writes.append((handle, value))
        return True

    def release(self, handle):
        self.open.discard(handle)


class BackendTestCase(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        clock = mock.patch.object(windows_monitor, "time")
        fake_time = clock.start()
        self.addCleanup(clock.stop)
        fake_time.monotonic.side_effect = lambda: self.now
        log = mock.patch.object(windows_monitor, "log")
        log.start()
        self.addCleanup(log.stop)

    def backend(self, api, **config):
        return WindowsDdcBackend(replace(Config(), **config), api)


class TestWindowsDdcBackend(BackendTestCase):
    def test_skips_the_laptop_panel_and_releases_its_handle(self):
        api = FakeApi(panel=None, external=[40, 80])
        self.assertEqual(self.backend(api).get_current_pct(), 50)
        self.assertEqual(api.open, {"external"})

    def test_writes_scale_to_the_monitors_own_maximum(self):
        api = FakeApi(external=[40, 80])
        self.backend(api).set_pct(25)
        self.assertEqual(api.writes, [("external", 20)])

    def test_monitor_is_chosen_by_number_or_name(self):
        for wanted, expected in ((None, 10), ("2", 20), ("BET", 20), ("3", None), ("nope", None)):
            api = FakeApi(alpha=[10, 100], beta=[20, 100])
            self.assertEqual(self.backend(api, monitor_display=wanted).get_current_pct(), expected, wanted)

    def test_a_single_failed_transaction_is_retried(self):
        api = FakeApi(external=[40, 100])
        backend = self.backend(api)
        backend.get_current_pct()
        api.failures = 1
        self.assertEqual(backend.get_current_pct(), 40)
        api.failures = 1
        backend.set_pct(60)
        self.assertEqual(api.monitors["external"][0], 60)
        self.assertFalse(backend.take_display_returned())

    def test_normal_start_does_not_count_as_returned(self):
        backend = self.backend(FakeApi(external=[40, 100]))
        backend.get_current_pct()
        self.assertFalse(backend.take_display_returned())

    def test_undocking_and_docking_is_reported_once(self):
        api = FakeApi(external=[40, 100])
        backend = self.backend(api)
        backend.get_current_pct()

        api.monitors = {}
        self.assertIsNone(backend.get_current_pct())
        with self.assertRaises(RuntimeError):
            backend.set_pct(70)
        self.assertFalse(backend.take_display_returned())

        api.monitors = {"external": [90, 100]}
        self.now += windows_monitor.RESCAN_INTERVAL_SECONDS
        self.assertEqual(backend.get_current_pct(), 90)
        self.assertTrue(backend.take_display_returned())
        self.assertFalse(backend.take_display_returned())

    def test_searching_for_a_missing_monitor_is_rate_limited(self):
        api = FakeApi()
        api.physical_monitors = mock.Mock(return_value=[])
        backend = self.backend(api)
        for _ in range(4):
            backend.get_current_pct()
        self.assertEqual(api.physical_monitors.call_count, 1)

    def test_a_long_gap_such_as_sleep_counts_as_returned(self):
        api = FakeApi(external=[40, 100])
        backend = self.backend(api)
        backend.get_current_pct()
        self.now += windows_monitor.UNOBSERVED_GAP_SECONDS + 1
        api.monitors["external"][0] = 15  # another computer changed it meanwhile
        self.assertEqual(backend.get_current_pct(), 15)
        self.assertTrue(backend.take_display_returned())

    def test_changing_the_monitor_setting_switches_monitors(self):
        api = FakeApi(alpha=[10, 100], beta=[20, 100])
        backend = self.backend(api)
        backend.get_current_pct()
        backend.set_config(replace(Config(), monitor_display="2"))
        self.assertEqual(backend.get_current_pct(), 20)
        self.assertEqual(api.open, {"beta"})
        self.assertTrue(backend.take_display_returned())


class TestDaemonWithReturningMonitor(unittest.TestCase):
    def test_a_returned_monitor_is_not_a_manual_change(self):
        # Otherwise docking would save a bogus permanent offset and pause Lunos for minutes.
        monitor = FakeMonitorController(current=20)
        daemon = make_daemon(monitor, override_poll_interval_seconds=0.0)
        monitor.current, monitor.returned = 80, True
        daemon.handle_reading(30.0)
        self.assertEqual(daemon.override_guard.offset_pct, 0)
        self.assertFalse(daemon.override_guard.active())
        self.assertEqual(monitor.current, daemon.current_pct)
        self.assertNotEqual(monitor.current, 80)  # the curve's own target was applied again

    def test_a_missing_monitor_is_reported_once_until_it_works_again(self):
        monitor = FakeMonitorController(current=20)
        daemon = make_daemon(monitor)
        works = monitor.ramp_to
        monitor.ramp_to = mock.Mock(side_effect=RuntimeError("gone"))
        with mock.patch.object(main, "notify") as notify:
            for _ in range(5):
                daemon.handle_reading(900.0)
            self.assertEqual(notify.call_count, 1)
            self.assertEqual(daemon._last_error, "gone")
            monitor.ramp_to = works
            daemon.handle_reading(900.0)
        self.assertEqual(monitor.current, 100)


class TestWindowsMode(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(main, "IS_WINDOWS", True)
        patch.start()
        self.addCleanup(patch.stop)

    def test_settings_window_gets_no_linux_only_fields(self):
        names = {entry["name"] for entry in main.config_schema(Config())}
        self.assertEqual(names, set(main.FIELD_SPECS) - main.LINUX_ONLY_FIELDS)

    def test_field_tables_only_name_existing_settings(self):
        self.assertLessEqual(main.LINUX_ONLY_FIELDS | set(main.WINDOWS_FIELD_SPECS), set(main.FIELD_SPECS))

    def test_controller_uses_the_windows_backend_and_never_powerdevil(self):
        with mock.patch.object(windows_monitor, "WindowsMonitorApi", lambda: FakeApi(external=[40, 100])), \
                mock.patch.object(main.PowerDevilBackend, "detect") as detect:
            controller = main.MonitorController(Config())
            self.assertEqual(controller.backend_name, "windows")
            self.assertEqual(controller.get_current_brightness_pct(), 40)
            self.assertIsNone(controller.maybe_adopt_powerdevil(40, force=True))
        detect.assert_not_called()

    def test_notify_never_runs_notify_send(self):
        config = replace(Config(), notifications_enabled=True, notification_timeout_ms=5)
        handler = mock.Mock()
        with mock.patch.object(main.subprocess, "run") as run:
            main.notify("hello", config)
            with mock.patch.object(main, "notification_handler", handler):
                main.notify("hello", config)
        run.assert_not_called()
        handler.assert_called_once_with("hello", 5)


@unittest.skipIf(lunos_windows is None, "PySide6 not installed")
class TestSingleProcessApp(unittest.TestCase):
    """The whole app minus the ctypes layer: sensor stream -> daemon thread -> monitor -> tray."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)

        sensor = fake_sensor.start()
        self.addCleanup(sensor.server_close)
        self.addCleanup(sensor.shutdown)

        self.api = FakeApi(panel=None, external=[20, 100])
        config = replace(
            Config(), sensor_url=f"http://127.0.0.1:{sensor.server_port}/events", offset_state_file=None,
            min_seconds_between_updates=0.0, transition_step_delay_seconds=0.0, notifications_enabled=False,
        )
        for patch in (
            mock.patch.object(main, "IS_WINDOWS", True),
            mock.patch.object(windows_monitor, "WindowsMonitorApi", lambda: self.api),
            mock.patch.object(main, "load_config", lambda *a: config),
            mock.patch.object(main, "save_config"),
            mock.patch.object(main, "log"),
            mock.patch.object(windows_monitor, "log"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

        self.client = lunos_windows.LocalClient()
        self.tray = tray.LunosTray(self.client, self.app, quit_label="Quit Lunos")
        self.client.start()
        self.addCleanup(self.client.stop, 10)  # before the patches above are undone

    def wait_for(self, condition, message):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            time.sleep(0.01)
        self.fail(message)

    def test_sensor_drives_monitor_and_settings_work(self):
        self.wait_for(lambda: self.api.monitors["external"][0] == 80, "brightness did not follow the light")
        self.wait_for(lambda: "80%" in self.tray._state_action.text(), "tray shows no live state")

        self.tray._set_offset(-10)
        self.wait_for(lambda: self.api.monitors["external"][0] == 70, "offset was not applied")

        self.tray.open_settings()
        dialog = self.tray._settings
        self.assertNotIn("prefer_powerdevil", dialog._editors)
        editor = dialog._editors["median_window"]
        editor.setValue(5)
        dialog.apply_changes()
        self.assertEqual(editor.value(), 5)  # must not snap back while the daemon still applies it
        self.assertEqual(dialog._collect()[0], {})
        self.wait_for(lambda: self.client._daemon.config.median_window == 5, "setting was not applied")
        self.wait_for(lambda: "Windows" in dialog.backend_status.text(), "no backend status")
        dialog.close()

        first = self.client._daemon
        self.tray._restart_daemon()
        self.wait_for(lambda: self.client._daemon not in (None, first), "daemon did not restart")

    def test_log_file_rotates(self):
        path = self.dir / "logs" / "lunos.log"
        log = lunos_windows.LogFile(path, max_bytes=200)
        for number in range(30):
            print(f"line {number}", file=log, flush=True)
        self.assertLess(path.stat().st_size, 300)
        self.assertTrue(path.with_suffix(".old.log").exists())
        self.assertIn("line 29", path.read_text())
        log._file.close()

    def test_stop_ends_the_daemon_thread(self):
        self.wait_for(lambda: self.api.writes, "daemon did not start")
        self.client.stop(10)
        self.assertFalse(self.client._thread.is_alive())

    def test_single_instance_without_flock(self):
        with mock.patch.object(tray, "fcntl", None):
            first = tray.SingleInstance(str(self.dir / "a.sock"), self.dir / "tray.lock")
            second = tray.SingleInstance(str(self.dir / "a.sock"), self.dir / "tray.lock")
            self.assertTrue(first.claim())
            self.assertFalse(second.claim())
            first._lock_file.unlock()


@unittest.skipUnless(sys.platform == "win32", "needs Windows")
class TestOnRealWindows(unittest.TestCase):
    """The parts no fake can stand in for: DLL bindings and registry."""

    def test_monitor_api_calls_succeed(self):
        # A CI machine has no DDC/CI monitor, so this proves the bindings, not a brightness change.
        api = windows_monitor.WindowsMonitorApi()
        for monitor in api.physical_monitors():
            self.assertIsInstance(monitor.description, str)
            api.read_vcp(monitor.handle, windows_monitor.VCP_BRIGHTNESS_CODE)
            api.release(monitor.handle)

    @unittest.skipIf(lunos_windows is None, "PySide6 not installed")
    def test_autostart_can_be_switched_on_and_off(self):
        with mock.patch.object(lunos_windows, "RUN_VALUE", "LunosTest"):
            self.addCleanup(lunos_windows.set_autostart, False)
            self.assertFalse(lunos_windows.autostart_enabled())
            lunos_windows.set_autostart(True)
            self.assertTrue(lunos_windows.autostart_enabled())
            lunos_windows.set_autostart(False)
            self.assertFalse(lunos_windows.autostart_enabled())
            lunos_windows.set_autostart(False)  # already off: no error


if __name__ == "__main__":
    unittest.main(verbosity=2)
