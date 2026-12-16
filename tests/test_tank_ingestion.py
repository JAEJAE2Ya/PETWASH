import unittest
from unittest.mock import patch

from server import main


class TankIngestionTest(unittest.TestCase):
    def test_late_sample_is_stored_without_replacing_latest(self):
        sample = {"tank_id": "A", "source": "mock", "temp_c": 21.5,
                  "turbidity_raw": 2000, "level_pct": 70,
                  "ts": "2026-12-04T01:30:00+00:00"}
        # The late sample sorts higher as text because its offset differs.
        older = dict(sample, ts="2026-12-04T10:00:00+09:00", temp_c=19.5)
        with patch.dict(main.state, {"tank_readings": {}}), \
                patch.object(main.influx, "write_tank_sensor") as write, \
                patch.object(main, "push") as push:
            main.on_mqtt_message(main.config.TOPIC_SENSOR, sample)
            main.on_mqtt_message(main.config.TOPIC_SENSOR, older)
            self.assertEqual(main.snapshot()["tank_readings"]["mock:A"], sample)
            self.assertEqual(write.call_count, 2)
            push.assert_called_once_with({"type": "tank_sensor", "data": sample})
