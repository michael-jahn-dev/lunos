#!/usr/bin/env python3
"""
Lunos for Windows - daemon and tray app in one process.

On Linux the two halves are separate services talking over a Unix socket. Windows
has neither systemd nor (in Python) Unix sockets, so here the daemon loop runs in
a background thread of the tray app and `LocalClient` calls Daemon.dispatch()
directly. No port is opened, nothing needs administrator rights, and quitting the
tray icon stops Lunos altogether.

    pythonw lunos_windows.py
"""

from __future__ import annotations

import getpass
import os
import sys
import threading
import time
import traceback
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
# The embeddable Python ignores the script's own directory, so it has to be added by hand.
# lib/ holds the bundled dependencies of the portable package.
sys.path[:0] = [str(APP_DIR), str(APP_DIR / "lib")]

from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QSystemTrayIcon  # noqa: E402

import main as daemon_module  # noqa: E402
import tray as tray_module  # noqa: E402

LOG_FILE = Path(daemon_module.WINDOWS_DATA_DIR) / "lunos.log"
MAX_LOG_BYTES = 1_000_000  # one line per reading adds up; keep this file plus one older one
CRASH_RESTART_DELAY_SECONDS = 5.0

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "Lunos"


class LogFile:
    """Stands in for stdout/stderr, which are None under pythonw.exe."""

    def __init__(self, path: Path, max_bytes: int = MAX_LOG_BYTES):
        self._path = path
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(path, "a", encoding="utf-8")

    def write(self, text: str) -> int:
        with self._lock:
            if self._file.tell() > self._max_bytes:
                self._rotate()
            if text.strip():
                self._file.write(time.strftime("%Y-%m-%d %H:%M:%S "))
            return self._file.write(text)

    def flush(self) -> None:
        with self._lock:
            self._file.flush()

    def _rotate(self) -> None:
        self._file.close()
        mode = "w"
        try:
            os.replace(self._path, self._path.with_suffix(".old.log"))
        except OSError:
            mode = "a"  # someone has it open; keep appending rather than losing lines
        self._file = open(self._path, mode, encoding="utf-8")


class LocalClient(QObject):
    """
    The same surface as tray.DaemonClient, minus the socket. Signals emitted from
    the daemon thread are delivered on the GUI thread by Qt.
    """

    stateChanged = Signal(object)
    availabilityChanged = Signal(bool)
    notificationRequested = Signal(str, int)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._daemon: daemon_module.Daemon | None = None
        self.available = False
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name="lunos-daemon", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Asks the daemon loop to end, so quitting doesn't cut off a write to the monitor. The
        timeout covers a loop blocked on a silent sensor; the thread then dies with the process."""
        self._stopping.set()
        self.send({"cmd": "restart"})
        self._thread.join(timeout)

    def send(self, request: dict, callback=None) -> None:
        daemon = self._daemon
        if daemon is None:
            reply = {"ok": False, "error": "daemon not running"}
        else:
            reply = daemon.dispatch(request["cmd"], request)
        if callback:
            callback(reply)

    def _run(self) -> None:
        """Plays the part of systemd's Restart=always."""
        while not self._stopping.is_set():
            crashed = False
            try:
                daemon = daemon_module.Daemon(daemon_module.load_config())
                daemon.add_snapshot_listener(self.stateChanged.emit)
                self._daemon = daemon
                self._set_available(True)
                if not self._stopping.is_set():
                    daemon.run()
            except Exception:
                crashed = True
                print(f"Daemon crashed, restarting:\n{traceback.format_exc()}", flush=True)
            self._daemon = None
            self._set_available(False)
            if crashed:
                self._stopping.wait(CRASH_RESTART_DELAY_SECONDS)

    def _set_available(self, available: bool) -> None:
        self.available = available
        self.availabilityChanged.emit(available)


# --------------------------------------------------------------------------- #
# Start with Windows (per user, no administrator rights)
# --------------------------------------------------------------------------- #

def autostart_command() -> str:
    interpreter = Path(sys.executable).with_name("pythonw.exe")
    return f'"{interpreter}" "{APP_DIR / "lunos_windows.py"}"'


def autostart_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, RUN_VALUE)[0] == autostart_command()
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


def add_windows_menu_items(tray: "tray_module.LunosTray") -> None:
    autostart = tray_module.QAction("Start with Windows", tray)
    autostart.setCheckable(True)
    autostart.setChecked(autostart_enabled())

    def toggle(checked: bool) -> None:
        try:
            set_autostart(checked)
        except OSError as error:  # e.g. locked down by the organisation
            print(f"Could not change autostart: {error}", flush=True)
            tray.icon.showMessage("Lunos", f"Could not change autostart: {error}")
        autostart.setChecked(autostart_enabled())

    autostart.triggered.connect(toggle)
    show_log = tray_module.QAction("Show log", tray)
    show_log.triggered.connect(lambda: os.startfile(LOG_FILE))
    tray.menu.insertActions(tray.quit_action, [autostart, show_log])
    tray.menu.insertSeparator(tray.quit_action)


def main() -> int:
    if sys.stdout is None or sys.stderr is None:
        sys.stdout = sys.stderr = LogFile(LOG_FILE)

    app = QApplication(sys.argv)
    app.setApplicationName("Lunos")
    app.setWindowIcon(tray_module.themed_icon("normal"))
    app.setQuitOnLastWindowClosed(False)

    # On Windows a QLocalServer name is a machine-wide pipe name, so it carries the user name.
    instance = tray_module.SingleInstance(
        f"lunos-tray-{getpass.getuser()}", Path(daemon_module.WINDOWS_DATA_DIR) / "tray.lock", app
    )
    if not instance.claim():
        return 0

    client = LocalClient(app)
    tray = tray_module.LunosTray(client, app, quit_label="Quit Lunos")
    add_windows_menu_items(tray)
    instance.raiseRequested.connect(tray.open_settings)

    client.notificationRequested.connect(
        lambda message, timeout_ms: tray.icon.showMessage(
            "Lunos", message, QSystemTrayIcon.MessageIcon.Information, timeout_ms
        )
    )
    daemon_module.notification_handler = client.notificationRequested.emit

    app.aboutToQuit.connect(client.stop)
    tray.show()
    client.start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
