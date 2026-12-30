"""
Turns a Raspberry Pi with a TSL2591 light sensor into the sensor Lunos reads from.

Replaces the ESP32: it serves the same kind of SSE stream (`/events`, one JSON object per
reading, same channel id), so the daemon only needs a different `sensor_url`.

Stdlib only and independent of main.py on purpose: it runs on another machine, one that
needs neither a venv nor the rest of Lunos.
"""

import argparse
import fcntl
import json
import math
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_PORT = 8080  # ports below 1024 need root
DEFAULT_BUS = 1  # the I2C bus on pins 3 (SDA) and 5 (SCL) of the Pi's header
EVENT_ID = "sensor-ambient_light"  # Config.sensor_event_id's default in main.py

SAMPLE_INTERVAL_SECONDS = 1.0
RETRY_DELAY_SECONDS = 5.0  # after a sensor error, e.g. a loose wire
CLIENT_TIMEOUT_SECONDS = 15.0  # how long a stuck client may block its own thread


def log(message: str) -> None:
    print(message, flush=True)


class SensorError(RuntimeError):
    """The sensor is missing or did not answer as expected."""


class I2CDevice:
    """One device on a Linux I2C bus, through the kernel's /dev/i2c-* interface."""

    I2C_SLAVE = 0x0703  # ioctl request from linux/i2c-dev.h

    def __init__(self, bus: int, address: int):
        self._fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        try:
            fcntl.ioctl(self._fd, self.I2C_SLAVE, address)
        except OSError:
            os.close(self._fd)
            raise

    def write(self, data: bytes) -> None:
        os.write(self._fd, data)

    def read(self, length: int) -> bytes:
        return os.read(self._fd, length)

    def close(self) -> None:
        os.close(self._fd)


class Tsl2591:
    """
    Minimal TSL2591 driver with automatic gain.

    The gain factors and the lux formula are the ones ESPHome uses, so readings stay
    comparable to an ESP32 running an ESPHome-based firmware.
    """

    ADDRESS = 0x29
    COMMAND = 0xA0
    REGISTER_ENABLE = 0x00
    REGISTER_CONTROL = 0x01
    REGISTER_DEVICE_ID = 0x12
    REGISTER_STATUS = 0x13
    REGISTER_CHANNELS = 0x14  # full spectrum, then infrared; 16 bits each, low byte first
    DEVICE_ID = 0x50
    POWER_ON = 0x03  # oscillator and light measurement
    POWER_OFF = 0x00

    # (value of the control register, amplification); the register's integration bits stay 0 = 100 ms
    GAINS = ((0x00, 1.0), (0x10, 25.0), (0x20, 400.0), (0x30, 9500.0))
    INTEGRATION_MS = 100.0
    LUX_FACTOR = 408.0
    MAX_COUNT = 36863  # the converter's limit at 100 ms

    # Far enough apart that a reading right after a gain change never asks for the change back
    TOO_BRIGHT_COUNT = 31000
    TARGET_COUNT = 20000

    def __init__(self, device: I2CDevice):
        self._device = device
        self._gain_index = 1
        found = self._read(self.REGISTER_DEVICE_ID, 1)[0]
        if found != self.DEVICE_ID:
            raise SensorError(f"The device at 0x{self.ADDRESS:02x} is not a TSL2591 (id 0x{found:02x})")
        self._apply_gain()

    def _write(self, register: int, value: int) -> None:
        self._device.write(bytes([self.COMMAND | register, value]))

    def _read(self, register: int, length: int) -> bytes:
        self._device.write(bytes([self.COMMAND | register]))
        data = self._device.read(length)
        if len(data) != length:
            raise SensorError("Incomplete answer from the sensor")
        return data

    def _apply_gain(self) -> None:
        # Off and on again, otherwise the next result may mix the old and the new gain
        self._write(self.REGISTER_ENABLE, self.POWER_OFF)
        self._write(self.REGISTER_CONTROL, self.GAINS[self._gain_index][0])
        self._write(self.REGISTER_ENABLE, self.POWER_ON)

    def _read_channels(self) -> tuple[int, int]:
        for _ in range(20):
            if self._read(self.REGISTER_STATUS, 1)[0] & 0x01:
                data = self._read(self.REGISTER_CHANNELS, 4)
                return int.from_bytes(data[:2], "little"), int.from_bytes(data[2:], "little")
            time.sleep(0.05)
        raise SensorError("The sensor does not finish its measurement")

    def _better_gain_index(self, full: int) -> int:
        if full >= self.TOO_BRIGHT_COUNT:
            return max(self._gain_index - 1, 0)
        if self._gain_index + 1 < len(self.GAINS):
            step = self.GAINS[self._gain_index + 1][1] / self.GAINS[self._gain_index][1]
            if full * step < self.TARGET_COUNT:
                return self._gain_index + 1
        return self._gain_index

    def read_lux(self) -> float | None:
        """The current illuminance, or None if it is too bright even at the lowest gain."""
        full, infrared = self._read_channels()
        for _ in self.GAINS:
            better = self._better_gain_index(full)
            if better == self._gain_index:
                break
            self._gain_index = better
            self._apply_gain()
            full, infrared = self._read_channels()

        if max(full, infrared) >= self.MAX_COUNT:
            return None
        if full == 0:
            return 0.0
        counts_per_lux = self.INTEGRATION_MS * self.GAINS[self._gain_index][1] / self.LUX_FACTOR
        lux = (full - infrared) * (1 - infrared / full) / counts_per_lux
        return max(lux, 0.0) if infrared <= full else 0.0

    def close(self) -> None:
        self._device.close()


class Broadcaster:
    """Hands the newest event to every connected client. Clients that are too slow skip events."""

    def __init__(self):
        self._condition = threading.Condition()
        self._sequence = 0
        self._event = b""

    def publish(self, event: bytes) -> None:
        with self._condition:
            self._sequence += 1
            self._event = event
            self._condition.notify_all()

    def wait_for_next(self, last_sequence: int, timeout: float) -> tuple[int, bytes] | None:
        """The newest event the caller has not seen yet, or None after `timeout` seconds."""
        with self._condition:
            if not self._condition.wait_for(lambda: self._sequence > last_sequence, timeout):
                return None
            return self._sequence, self._event


def lux_event(lux: float) -> bytes:
    value = round(lux, 2)
    payload = json.dumps({"id": EVENT_ID, "state": f"{value} lx", "value": value})
    return f"event: state\ndata: {payload}\n\n".encode()


def log_event(message: str) -> bytes:
    """Not JSON, so the daemon shows it in its own log, like an ESP32's log lines."""
    return f"event: log\ndata: {message}\n\n".encode()


def sample_forever(open_sensor, broadcaster: Broadcaster, stop: threading.Event) -> None:
    """Publishes one reading per interval and reopens the sensor after an error."""
    last_problem = None

    def report(problem: str) -> None:
        nonlocal last_problem
        if problem != last_problem:  # not once per second while it lasts
            log(problem)
        last_problem = problem
        broadcaster.publish(log_event(problem))

    while not stop.is_set():
        sensor = None
        try:
            sensor = open_sensor()
            while not stop.is_set():
                lux = sensor.read_lux()
                if lux is None or not math.isfinite(lux):
                    report("Too much light for the sensor")
                else:
                    if last_problem is not None:
                        log("The sensor delivers readings again")
                        last_problem = None
                    broadcaster.publish(lux_event(lux))
                stop.wait(SAMPLE_INTERVAL_SECONDS)
        except (OSError, SensorError) as exc:
            report(f"Sensor error: {exc}")
            stop.wait(RETRY_DELAY_SECONDS)
        finally:
            if sensor is not None:
                sensor.close()


class SensorServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], broadcaster: Broadcaster):
        super().__init__(address, SensorRequestHandler)
        self.broadcaster = broadcaster


class SensorRequestHandler(BaseHTTPRequestHandler):
    timeout = CLIENT_TIMEOUT_SECONDS

    def do_GET(self) -> None:
        if self.path != "/events":
            self.send_error(404)
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            sequence = 0
            while True:
                event = self.server.broadcaster.wait_for_next(sequence, timeout=10.0)
                if event is None:
                    self.wfile.write(b": keep-alive\n\n")  # also notices a client that is gone
                else:
                    sequence, data = event
                    self.wfile.write(data)
        except OSError:
            pass  # the client disconnected

    def log_message(self, format: str, *args) -> None:
        pass  # one line per connection has no value in the journal


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve a TSL2591 light sensor to Lunos")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--bus", type=int, default=DEFAULT_BUS, help="number of the I2C bus (/dev/i2c-N)")
    parser.add_argument("--once", action="store_true", help="print a single reading and exit, to check the wiring")
    args = parser.parse_args()

    def open_sensor() -> Tsl2591:
        device = I2CDevice(args.bus, Tsl2591.ADDRESS)
        try:
            return Tsl2591(device)
        except BaseException:
            device.close()
            raise

    if args.once:
        try:
            sensor = open_sensor()
            lux = sensor.read_lux()
        except (OSError, SensorError) as exc:
            raise SystemExit(f"Sensor error: {exc}")
        print("Too much light for the sensor" if lux is None else f"{lux:.2f} lx")
        return

    broadcaster = Broadcaster()
    stop = threading.Event()
    server = SensorServer(("", args.port), broadcaster)
    threading.Thread(target=sample_forever, args=(open_sensor, broadcaster, stop), daemon=True).start()
    log(f"Serving the light sensor on port {args.port} at /events")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
