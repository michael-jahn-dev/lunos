#!/usr/bin/env python3
"""
Lunos on Windows - external-monitor brightness over DDC/CI, via dxva2.dll.

The Windows counterpart of `DdcutilBackend`: same protocol, same VCP code, but
through the monitor configuration API that ships with Windows, called with
`ctypes` so no extra dependency, driver or administrator rights are involved.

Imports nothing from `main` (see control.py for why); `main` imports this module
only when running on Windows. `WindowsMonitorApi` is the thin ctypes layer and
the only part that cannot run elsewhere - the backend takes it as an argument, so
the tests drive it with a fake.
"""

from __future__ import annotations

import time
from typing import Any, NamedTuple


VCP_BRIGHTNESS_CODE = 0x10

DDC_ATTEMPTS = 3                 # single DDC/CI transactions fail now and then on healthy hardware
DDC_RETRY_DELAY_SECONDS = 0.05
RESCAN_INTERVAL_SECONDS = 5.0    # while undocked, how often to look for a monitor again
UNOBSERVED_GAP_SECONDS = 60.0    # longer than this without a poll means sleep or a sensor outage


def log(message: str) -> None:
    print(message, flush=True)


class PhysicalMonitor(NamedTuple):
    handle: Any
    description: str


class WindowsMonitorApi:
    """ctypes bindings for the four calls Lunos needs."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._wintypes = wintypes
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._dxva2 = ctypes.WinDLL("dxva2", use_last_error=True)

        class PHYSICAL_MONITOR(ctypes.Structure):
            _pack_ = 1
            _layout_ = "ms"
            _fields_ = [("handle", wintypes.HANDLE), ("description", wintypes.WCHAR * 128)]

        self._physical_monitor_type = PHYSICAL_MONITOR
        self._enum_proc_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
        )

        # Explicit argtypes throughout: handles are 64-bit and ctypes would pass them as int.
        self._user32.EnumDisplayMonitors.argtypes = [
            wintypes.HDC, ctypes.POINTER(wintypes.RECT), self._enum_proc_type, wintypes.LPARAM
        ]
        self._user32.EnumDisplayMonitors.restype = wintypes.BOOL
        self._dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.argtypes = [
            wintypes.HMONITOR, ctypes.POINTER(wintypes.DWORD)
        ]
        self._dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.restype = wintypes.BOOL
        self._dxva2.GetPhysicalMonitorsFromHMONITOR.argtypes = [
            wintypes.HMONITOR, wintypes.DWORD, ctypes.POINTER(PHYSICAL_MONITOR)
        ]
        self._dxva2.GetPhysicalMonitorsFromHMONITOR.restype = wintypes.BOOL
        self._dxva2.GetVCPFeatureAndVCPFeatureReply.argtypes = [
            wintypes.HANDLE, wintypes.BYTE, ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ]
        self._dxva2.GetVCPFeatureAndVCPFeatureReply.restype = wintypes.BOOL
        self._dxva2.SetVCPFeature.argtypes = [wintypes.HANDLE, wintypes.BYTE, wintypes.DWORD]
        self._dxva2.SetVCPFeature.restype = wintypes.BOOL
        self._dxva2.DestroyPhysicalMonitor.argtypes = [wintypes.HANDLE]
        self._dxva2.DestroyPhysicalMonitor.restype = wintypes.BOOL

    def physical_monitors(self) -> list[PhysicalMonitor]:
        ctypes, wintypes = self._ctypes, self._wintypes
        logical: list[Any] = []

        def collect(hmonitor, _hdc, _rect, _data):
            logical.append(hmonitor)
            return True

        self._user32.EnumDisplayMonitors(None, None, self._enum_proc_type(collect), 0)

        found: list[PhysicalMonitor] = []
        for hmonitor in logical:
            count = wintypes.DWORD()
            if not self._dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(hmonitor, ctypes.byref(count)):
                continue
            if not count.value:
                continue
            entries = (self._physical_monitor_type * count.value)()
            if self._dxva2.GetPhysicalMonitorsFromHMONITOR(hmonitor, count.value, entries):
                found.extend(PhysicalMonitor(entry.handle, entry.description) for entry in entries)
        return found

    def read_vcp(self, handle: Any, code: int) -> tuple[int, int] | None:
        """(current, maximum), or None if the monitor did not answer."""
        ctypes, wintypes = self._ctypes, self._wintypes
        current, maximum = wintypes.DWORD(), wintypes.DWORD()
        ok = self._dxva2.GetVCPFeatureAndVCPFeatureReply(
            handle, code, None, ctypes.byref(current), ctypes.byref(maximum)
        )
        return (current.value, maximum.value) if ok else None

    def write_vcp(self, handle: Any, code: int, value: int) -> bool:
        return bool(self._dxva2.SetVCPFeature(handle, code, value))

    def release(self, handle: Any) -> None:
        self._dxva2.DestroyPhysicalMonitor(handle)


class WindowsDdcBackend:
    """
    Drives brightness through the Windows monitor configuration API.

    Unlike the desktop setup Lunos was written for, a laptop loses and regains its
    external monitor all the time (undocking, sleep), and the monitor may well have
    been changed by another computer in between. So this backend keeps looking for a
    monitor while there is none, and reports through take_display_returned() when the
    brightness it sees next must be taken as a new baseline instead of being
    mistaken for a manual change - which would be saved as a permanent offset.

    The built-in laptop panel does not speak DDC/CI and is skipped by itself.
    """

    supports_ramping = True

    def __init__(self, config: Any, api: Any = None):
        self._config = config
        self._api = api or WindowsMonitorApi()
        self._handle: Any = None
        self._maximum = 0
        self._lost = False       # no usable monitor since the last successful access
        self._returned = False   # ...and now there is one again
        self._next_scan_monotonic = 0.0
        self._last_read_monotonic: float | None = None

    def set_config(self, config: Any) -> None:
        changed = config.monitor_display != self._config.monitor_display
        self._config = config
        if changed:
            self._drop_monitor()
            self._next_scan_monotonic = 0.0

    def take_display_returned(self) -> bool:
        returned, self._returned = self._returned, False
        return returned

    def get_current_pct(self) -> int | None:
        now = time.monotonic()
        if self._last_read_monotonic is not None and now - self._last_read_monotonic > UNOBSERVED_GAP_SECONDS:
            # Nobody was watching (sleep, sensor offline): handle and brightness may both be stale.
            self._drop_monitor()
            self._next_scan_monotonic = 0.0
        self._last_read_monotonic = now

        if not self._acquire():
            return None
        reading = self._read(self._handle)
        if reading is None:
            self._drop_monitor()
            return None
        current, self._maximum = reading
        return round(current / self._maximum * 100)

    def set_pct(self, pct: int) -> None:
        if not self._acquire():
            raise RuntimeError("No external monitor answers over DDC/CI")
        value = round(pct / 100 * self._maximum)
        for attempt in range(DDC_ATTEMPTS):
            if attempt:
                time.sleep(DDC_RETRY_DELAY_SECONDS)
            if self._api.write_vcp(self._handle, VCP_BRIGHTNESS_CODE, value):
                return
        self._drop_monitor()
        raise RuntimeError("The monitor rejected the brightness change (DDC/CI)")

    # -- internals ---------------------------------------------------------- #

    def _read(self, handle: Any) -> tuple[int, int] | None:
        for attempt in range(DDC_ATTEMPTS):
            if attempt:
                time.sleep(DDC_RETRY_DELAY_SECONDS)
            reading = self._api.read_vcp(handle, VCP_BRIGHTNESS_CODE)
            if reading is not None and reading[1] > 0:
                return reading
        return None

    def _drop_monitor(self) -> None:
        if self._handle is not None:
            self._api.release(self._handle)
            self._handle = None
        self._lost = True

    def _acquire(self) -> bool:
        if self._handle is not None:
            return True
        now = time.monotonic()
        if now < self._next_scan_monotonic:
            return False
        self._next_scan_monotonic = now + RESCAN_INTERVAL_SECONDS

        usable: list[tuple[PhysicalMonitor, int]] = []
        for monitor in self._api.physical_monitors():
            reading = self._read(monitor.handle)
            if reading is None:
                self._api.release(monitor.handle)
            else:
                usable.append((monitor, reading[1]))

        chosen = self._choose([monitor for monitor, _ in usable])
        for index, (monitor, maximum) in enumerate(usable):
            if index == chosen:
                self._handle, self._maximum = monitor.handle, maximum
                log(f"Using monitor {index + 1} of {len(usable)}: {monitor.description}")
            else:
                self._api.release(monitor.handle)

        if self._handle is None:
            self._lost = True
            return False
        if self._lost:
            self._lost = False
            self._returned = True
        return True

    def _choose(self, monitors: list[PhysicalMonitor]) -> int | None:
        """monitor_display is a 1-based number among the DDC/CI-capable monitors, or part
        of a name. Most monitors are just "Generic PnP Monitor", hence the number."""
        wanted = self._config.monitor_display
        if not monitors:
            return None
        if not wanted:
            return 0
        if wanted.isdigit():
            index = int(wanted) - 1
            return index if 0 <= index < len(monitors) else None
        for index, monitor in enumerate(monitors):
            if wanted.lower() in monitor.description.lower():
                return index
        return None
