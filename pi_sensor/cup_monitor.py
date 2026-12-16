"""Monitor the D5 distance and the single DS18B20 on GPIO4."""
import argparse
import json
import time
from pathlib import Path

from .sensors import PiSensors, SensorError


def read_temperature(sensors):
    devices = sorted(Path("/sys/bus/w1/devices").glob("28-*"))
    if len(devices) != 1:
        raise SensorError("Expected one DS18B20; detected {}".format(len(devices)))
    sensors.tanks["A"]["rom"] = devices[0].name
    return sensors.temperature("A")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int)
    parser.add_argument("--temperature-only", action="store_true")
    args = parser.parse_args()
    if args.samples is not None and args.samples < 1:
        parser.error("--samples must be positive")
    sensors = PiSensors({"A": {"gpio": 5}}, 0x04)
    probes = [("temp_c", lambda: read_temperature(sensors))]
    if not args.temperature_only:
        probes.append(("distance_cm", lambda: round(sensors.distance("A"), 2)))
    count = 0
    try:
        while args.samples is None or count < args.samples:
            deadline = time.monotonic() + 1
            row = {}
            for name, probe in probes:
                try:
                    row[name] = probe()
                except (SensorError, OSError, RuntimeError, ImportError) as exc:
                    row[name] = None
                    row[name + "_error"] = str(exc)
            print(json.dumps(row), flush=True)
            count += 1
            if args.samples is None or count < args.samples:
                time.sleep(max(0, deadline - time.monotonic()))
    except KeyboardInterrupt:
        pass
    finally:
        sensors.close()


if __name__ == "__main__":
    main()
