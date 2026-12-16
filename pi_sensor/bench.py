"""Read the D5 sonar and, when enabled, the A0 ADC locally on the Pi."""
import argparse
import json
import logging
import math
from pathlib import Path
import subprocess
import time
from datetime import datetime, timezone

from .sensors import PiSensors, SensorError


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, help="omit for continuous output")
    parser.add_argument("--interval", type=float, default=1)
    parser.add_argument("--adc-address", choices=("0x04", "0x08"),
                        help="enable A0 after verifying the divider voltage")
    args = parser.parse_args(argv)
    if args.samples is not None and args.samples < 1:
        parser.error("--samples must be positive")
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be positive and finite")

    sensors = PiSensors({"A": {"gpio": 5, "adc": 0}},
                        int(args.adc_address or "0x04", 16))
    probes = [("distance_cm", sensors.distance)]
    if args.adc_address:
        if not Path("/dev/i2c-1").exists():
            try:
                subprocess.run(["sudo", "dtoverlay", "i2c1"], check=True)
            except (OSError, subprocess.CalledProcessError) as exc:
                logging.warning("I2C activation failed: %s", exc)
        probes.append(("turbidity_raw", sensors.turbidity))
    remaining = args.samples
    success = True
    try:
        while remaining is None or remaining > 0:
            reading = {}
            for key, probe in probes:
                try:
                    value = probe("A")
                    reading[key] = round(value, 2) if key == "distance_cm" else value
                except (SensorError, OSError, RuntimeError, ImportError) as exc:
                    logging.warning("%s: %s", key, exc)
                    reading[key] = None
                    success = False
            if args.adc_address:
                reading["a0_v"] = None
                if reading["turbidity_raw"] is not None:
                    try:
                        sensors.bus.write_byte(sensors.adc_address, 0x20)
                        reading["a0_v"] = sensors.bus.read_word_data(sensors.adc_address, 0x20) / 1000
                    except OSError as exc:
                        logging.warning("a0_v: %s", exc)
                        success = False
            reading["ts"] = datetime.now(timezone.utc).isoformat()
            print(json.dumps(reading), flush=True)
            if remaining is not None:
                remaining -= 1
            if remaining != 0:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130
    finally:
        sensors.close()
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
