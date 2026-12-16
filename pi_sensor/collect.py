"""Run A/B collection or test one physical sensor without MQTT."""
import argparse
import json
import logging
import math
import os
import time
from contextlib import nullcontext
from pathlib import Path

from .collector import LOG, TANKS, MockSensors, collect_tank
from .publisher import Publisher
from .sensors import PiSensors, SensorError

ENV_FILE = Path(__file__).with_name(".env")


def read_config():
    config = {}
    if ENV_FILE.exists():
        for number, line in enumerate(ENV_FILE.read_text(encoding="utf-8-sig").splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, separator, value = line.partition("=")
            if not separator or not key.strip():
                raise ValueError("Invalid {}:{}".format(ENV_FILE, number))
            config[key.strip()] = value.strip()
    config.update(os.environ)
    return config


def pi_sensors(config, need_level):
    address = int(config.get("ADC_ADDRESS", "0x04"), 0)
    if address not in (0x04, 0x08):
        raise ValueError("ADC_ADDRESS must be 0x04 or 0x08")
    tanks = {}
    for tank, adc, gpio in (("A", 0, 5), ("B", 2, 16)):
        tanks[tank] = {
            "rom": config.get(tank + "_W1_ID", ""),
            "adc": int(config.get(tank + "_ADC_CHANNEL", adc)),
            "gpio": int(config.get(tank + "_SONAR_BCM", gpio)),
            "empty": float(config.get(tank + "_EMPTY_CM") or "nan"),
            "full": float(config.get(tank + "_FULL_CM") or "nan"),
        }
    for tank, pin in tanks.items():
        if not 0 <= pin["adc"] <= 7 or pin["gpio"] not in (5, 16, 18, 22, 24, 26):
            raise ValueError("Check ADC or Grove digital pin for tank " + tank)
        if need_level and not 2 <= pin["full"] < pin["empty"] <= 350:
            raise ValueError("Set measured {}_FULL_CM and {}_EMPTY_CM (2 <= full < empty <= 350)"
                             .format(tank, tank))
    for key in ("adc", "gpio", "rom"):
        if tanks["A"][key] != "" and tanks["A"][key] == tanks["B"][key]:
            raise ValueError("A/B must use different " + key + " values")
    return PiSensors(tanks, address)


def run(args, config):
    if args.probe:
        sensors = pi_sensors(config, need_level=False)
        try:
            read = getattr(sensors, args.probe)
            for _ in range(args.samples):
                print("{} {}: {}".format(args.tank, args.probe, read(args.tank)), flush=True)
                if args.samples > 1:
                    time.sleep(0.2)
        finally:
            sensors.close()
        return 0

    interval = float(config.get("SAMPLE_INTERVAL_S", "2"))
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("SAMPLE_INTERVAL_S must be a positive finite number")
    sensors = MockSensors() if args.mode == "mock" else pi_sensors(config, need_level=True)
    try:
        transport = nullcontext()
        if not args.stdout:
            host = config.get("MQTT_HOST", "127.0.0.1")
            port = int(config.get("MQTT_PORT", "1883"))
            if not host or not 1 <= port <= 65535:
                raise ValueError("Set a valid MQTT_HOST and MQTT_PORT")
            transport = Publisher(host, port, config.get("MQTT_USERNAME"),
                                  config.get("MQTT_PASSWORD"), args.mode)
        with transport as publisher:
            if args.once and publisher and not publisher.online.wait(10):
                LOG.error("MQTT connection timed out")
                return 1
            while True:
                started = time.monotonic()
                success = True
                for tank in TANKS:
                    data = collect_tank(sensors, tank, args.mode)
                    if publisher:
                        success &= publisher.publish(data, wait=args.once)
                    else:
                        print(json.dumps(data, allow_nan=False), flush=True)
                    if args.once and None in data.values():
                        success = False
                if args.once:
                    return 0 if success else 1
                time.sleep(max(0, interval - (time.monotonic() - started)))
    finally:
        if isinstance(sensors, PiSensors):
            sensors.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "real"), default="mock")
    parser.add_argument("--stdout", action="store_true", help="Print JSON without MQTT")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--probe", choices=("temperature", "turbidity", "distance"))
    parser.add_argument("--tank", choices=TANKS, default="A")
    parser.add_argument("--samples", type=int, default=1)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return run(args, read_config())
    except KeyboardInterrupt:
        return 130
    except (ValueError, SensorError, OSError, RuntimeError, ImportError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
