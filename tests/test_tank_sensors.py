import json
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

from pi_sensor.collect import run
from pi_sensor.collector import collect_tank, MockSensors
from pi_sensor.sensors import PiSensors, SensorError, level_percent, parse_temperature
from server.tank_sensor import validate_tank_reading


class TankSensorsTest(unittest.TestCase):
    def test_mock_a_and_b_follow_wire_contract(self):
        readings = [validate_tank_reading(json.loads(json.dumps(
            collect_tank(MockSensors(), tank, "mock")
        ))) for tank in ("A", "B")]
        self.assertEqual([r["tank_id"] for r in readings], ["A", "B"])
        for r in readings:
            self.assertEqual(set(r), {
                "tank_id", "source", "temp_c", "turbidity_raw", "level_pct", "ts"
            })
            self.assertEqual(r["source"], "mock")

    def test_sensor_failure_keeps_the_other_fields(self):
        class BadProbe(MockSensors):
            def temperature(self, tank):
                raise SensorError("CRC")

        with self.assertLogs("petwash.pi", level="WARNING"):
            reading = collect_tank(BadProbe(), "A", "real")
        self.assertIsNone(reading["temp_c"])
        self.assertIsInstance(reading["turbidity_raw"], int)
        self.assertIsInstance(reading["level_pct"], float)
        self.assertEqual(validate_tank_reading(reading), reading)

    def test_temperature_and_level(self):
        self.assertEqual(parse_temperature("aa YES\naa t=23500\n"), 23.5)
        with self.assertRaises(SensorError):
            parse_temperature("aa NO\naa t=23500")
        self.assertEqual(level_percent(12, 16, 8), 50)
        self.assertEqual(level_percent(20, 16, 8), 0)
        self.assertEqual(level_percent(6, 16, 8), 100)
        with self.assertRaises(ValueError):
            level_percent(12, 8, 16)

    def test_bad_payload_is_rejected(self):
        reading = collect_tank(MockSensors(), "A", "mock")
        for key, value in (("turbidity_raw", 4096), ("temp_c", float("nan")),
                           ("level_pct", True), ("ts", "2026-12-04T01:00:00"),
                           ("source", "other")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_tank_reading(dict(reading, **{key: value}))

    def test_real_once_reports_failure_but_emits_both_tanks(self):
        args = Namespace(probe=None, mode="real", stdout=True, once=True)
        readings = [
            {"tank_id": "A", "temp_c": None, "turbidity_raw": 120, "level_pct": 40.0},
            {"tank_id": "B", "temp_c": 21.0, "turbidity_raw": 240, "level_pct": 60.0},
        ]
        output = StringIO()
        with patch("pi_sensor.collect.pi_sensors", return_value=Mock()), \
                patch("pi_sensor.collect.collect_tank", side_effect=readings), \
                redirect_stdout(output):
            code = run(args, {})
        self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()], readings)
        self.assertEqual(code, 1)

    def test_adc_channel_register_and_unsigned_range(self):
        sensors = PiSensors({"A": {"adc": 0}, "B": {"adc": 2}}, 0x08)
        sensors.bus = Mock()
        sensors.bus.read_word_data.side_effect = [0, 4095, 4096]
        self.assertEqual(sensors.turbidity("A"), 0)
        sensors.bus.write_byte.assert_called_with(0x08, 0x10)
        self.assertEqual(sensors.turbidity("B"), 4095)
        sensors.bus.read_word_data.assert_called_with(0x08, 0x12)
        with self.assertRaises(SensorError):
            sensors.turbidity("B")
