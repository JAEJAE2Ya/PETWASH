"""Publish real tank A readings using the team's existing MQTT contract."""
import argparse
from datetime import datetime, timezone
from itertools import count
import json
from pathlib import Path
import time

from .collector import TOPIC
from .sensors import PiSensors, SensorError, level_percent

CLEAR_WATER_LOW_RAW = 2440


def relative_turbidity(raw):
    return round(max(0, 100 * (CLEAR_WATER_LOW_RAW - raw) / CLEAR_WATER_LOW_RAW), 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=1883)
    run_mode = parser.add_mutually_exclusive_group()
    run_mode.add_argument("--samples", type=int, default=1)
    run_mode.add_argument("--continuous", action="store_true")
    parser.add_argument("--empty-cm", type=float)
    parser.add_argument("--full-cm", type=float)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    limits = (args.empty_cm, args.full_cm)
    if limits != (None, None):
        if None in limits or not 2 <= args.full_cm < args.empty_cm <= 350:
            parser.error("set both calibration distances: 2 <= full < empty <= 350 cm")

    from paho.mqtt.publish import single

    sensors = PiSensors({"A": {"adc": 0, "gpio": 5}}, 0x04)
    try:
        for index in (count() if args.continuous else range(args.samples)):
            turbidity = None
            temperature = None
            try:
                raw = sensors.turbidity("A")
                if raw in (0, 4095):
                    raise SensorError("ADC at measurement limit: {}".format(raw))
                turbidity = relative_turbidity(raw)
            except (OSError, RuntimeError, SensorError) as exc:
                print("A0 measurement failed: {}".format(exc), flush=True)
            try:
                devices = sorted(Path("/sys/bus/w1/devices").glob("28-*"))
                if len(devices) != 1:
                    raise SensorError("Expected one DS18B20; detected {}".format(len(devices)))
                sensors.tanks["A"]["rom"] = devices[0].name
                temperature = sensors.temperature("A")
            except (OSError, RuntimeError, SensorError) as exc:
                print("Temperature measurement failed: {}".format(exc), flush=True)
            level = None
            distance = None
            if limits != (None, None):
                try:
                    distance = sensors.distance("A")
                    level = level_percent(distance, *limits)
                except (OSError, RuntimeError, SensorError) as exc:
                    print("D5 measurement failed: {}".format(exc), flush=True)
            payload = json.dumps({
                "tank_id": "A", "source": "real", "temp_c": temperature,
                "turbidity_pct": turbidity, "level_pct": level,
                "distance_cm": round(distance, 2) if distance is not None else None,
                "ts": datetime.now(timezone.utc).isoformat(),
            }, allow_nan=False)
            try:
                single(TOPIC, payload, qos=1, hostname=args.host, port=args.port)
                print(payload, flush=True)
            except OSError as exc:
                if not args.continuous:
                    raise
                print("MQTT connection failed: {}; retrying".format(exc), flush=True)
            if args.continuous or index + 1 < args.samples:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        sensors.close()


if __name__ == "__main__":
    main()
