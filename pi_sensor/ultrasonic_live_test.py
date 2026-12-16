"""Print D5 distance and A0 turbidity; stop with Ctrl+C."""
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pi_sensor.bench import main


if __name__ == "__main__":
    raise SystemExit(main(["--adc-address", "0x04"] + sys.argv[1:]))
