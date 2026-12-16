"""Collect one independent sample per wash tank."""
import logging
import random
from datetime import datetime, timezone

from .sensors import SensorError

LOG = logging.getLogger("petwash.pi")
TOPIC = "petwash/sensor/wash"
TANKS = ("A", "B")


class MockSensors:
    def temperature(self, tank):
        return round(random.uniform(21, 23) + (tank == "B") * 2, 2)

    def turbidity(self, tank):
        return random.randint(1800, 2100) + (tank == "A") * 500

    def level(self, tank):
        return round(random.uniform(60, 75) + (tank == "B") * 10, 1)


def collect_tank(sensors, tank, source):
    data = {"tank_id": tank, "source": source}
    for field, read in (("temp_c", sensors.temperature),
                        ("turbidity_raw", sensors.turbidity),
                        ("level_pct", sensors.level)):
        try:
            data[field] = read(tank)
        except (SensorError, OSError, RuntimeError, ImportError) as exc:
            LOG.warning("Tank %s / %s: %s", tank, field, exc)
            data[field] = None
    data["ts"] = datetime.now(timezone.utc).isoformat()
    return data
