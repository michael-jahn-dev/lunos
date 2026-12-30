"""Tests for sensor_server.py, with a simulated TSL2591 instead of real hardware."""

import threading
import unittest
from dataclasses import replace
from unittest import mock

import main
import sensor_server
from sensor_server import Broadcaster, SensorError, SensorServer, Tsl2591, log_event, lux_event, sample_forever


class FakeTsl2591Chip:
    """Behaves like the chip on the bus: `light` is the count at gain 1x, before clipping."""

    def __init__(self, light: float, infrared_share: float = 0.0, device_id: int = 0x50):
        self.light = light
        self.infrared_share = infrared_share
        self.registers = {0x00: 0, 0x01: 0, 0x12: device_id}
        self.selected = 0
        self.closed = False

    def write(self, data: bytes) -> None:
        self.selected = data[0] & 0x1F
        if len(data) == 2:
            self.registers[self.selected] = data[1]

    def read(self, length: int) -> bytes:
        if self.selected == 0x13:
            return bytes([0x01 if self.registers[0x00] == 0x03 else 0x00])
        if self.selected == 0x14:
            gain = dict(Tsl2591.GAINS)[self.registers[0x01]]
            full = min(int(self.light * gain), Tsl2591.MAX_COUNT)
            infrared = min(int(self.light * self.infrared_share * gain), Tsl2591.MAX_COUNT)
            return full.to_bytes(2, "little") + infrared.to_bytes(2, "little")
        return bytes([self.registers[self.selected]])

    def close(self) -> None:
        self.closed = True


class TestTsl2591(unittest.TestCase):
    def test_lux_is_right_across_the_whole_range(self):
        for expected in (0.05, 1, 40, 300, 1000, 20000, 100000):
            with self.subTest(lux=expected):
                sensor = Tsl2591(FakeTsl2591Chip(light=expected * 100 / 408))
                self.assertAlmostEqual(sensor.read_lux(), expected, delta=expected * 0.02)

    def test_infrared_light_is_subtracted(self):
        sensor = Tsl2591(FakeTsl2591Chip(light=100, infrared_share=0.5))
        self.assertAlmostEqual(sensor.read_lux(), 100 * 0.5 * 0.5 * 4.08, delta=1)

    def test_darkness_is_zero(self):
        self.assertEqual(Tsl2591(FakeTsl2591Chip(light=0)).read_lux(), 0.0)

    def test_saturation_gives_no_reading(self):
        self.assertIsNone(Tsl2591(FakeTsl2591Chip(light=1_000_000)).read_lux())

    def test_the_gain_follows_a_change_and_then_stays_put(self):
        chip = FakeTsl2591Chip(light=0.01)
        sensor = Tsl2591(chip)
        sensor.read_lux()
        self.assertEqual(chip.registers[0x01], 0x30)
        for light in (20000, 1240, 800, 78, 3.2, 0.01):
            chip.light = light
            self.assertAlmostEqual(sensor.read_lux(), light * 4.08, delta=light * 0.1)
            with mock.patch.object(sensor, "_apply_gain") as apply_gain:
                sensor.read_lux()
            apply_gain.assert_not_called()

    def test_another_chip_is_rejected(self):
        with self.assertRaises(SensorError):
            Tsl2591(FakeTsl2591Chip(light=1, device_id=0x44))


class TestSampling(unittest.TestCase):
    def test_a_sensor_error_is_reported_and_the_sensor_reopened(self):
        published, stop = [], threading.Event()
        broken, working = mock.Mock(), mock.Mock()
        broken.read_lux.side_effect = OSError("Remote I/O error")
        working.read_lux.return_value = 12.0

        class Recorder:
            def publish(self, event):
                published.append(event)
                if len(published) == 2:
                    stop.set()

        with mock.patch.object(sensor_server, "RETRY_DELAY_SECONDS", 0), mock.patch.object(sensor_server, "log"):
            sample_forever(mock.Mock(side_effect=[broken, working]), Recorder(), stop)

        self.assertEqual(published, [log_event("Sensor error: Remote I/O error"), lux_event(12.0)])
        broken.close.assert_called_once()
        working.close.assert_called_once()


class TestStream(unittest.TestCase):
    """The real server, read by the daemon's real client code."""

    def setUp(self):
        self.broadcaster = Broadcaster()
        self.server = SensorServer(("127.0.0.1", 0), self.broadcaster)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def test_the_daemon_understands_the_stream(self):
        stop = threading.Event()
        self.addCleanup(stop.set)

        def publish():
            while not stop.wait(0.02):
                self.broadcaster.publish(log_event("Too much light for the sensor"))
                stop.wait(0.02)
                self.broadcaster.publish(lux_event(123.456))

        threading.Thread(target=publish, daemon=True).start()
        config = replace(main.Config(), sensor_url=f"{self.url}/events")
        with mock.patch.object(main, "log"):
            readings = main.read_ambient_lux_values(config)
            self.assertEqual([next(readings), next(readings)], [123.46, 123.46])
            readings.close()

    def test_other_paths_are_not_found(self):
        self.assertEqual(main.requests.get(f"{self.url}/", timeout=5).status_code, 404)


if __name__ == "__main__":
    unittest.main()
