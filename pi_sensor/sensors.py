"""Raspberry Pi sensor drivers. Hardware imports are local to the drivers."""
import re
import time
from pathlib import Path


class SensorError(Exception):
    """A reading could not be obtained."""


def parse_temperature(text):
    lines = text.splitlines()
    if not lines or not lines[0].endswith("YES"):
        raise SensorError("DS18B20 CRC failed")
    match = re.search(r"\bt=(-?\d+)$", lines[1]) if len(lines) > 1 else None
    if not match:
        raise SensorError("DS18B20 reading missing")
    value = int(match.group(1)) / 1000
    if not -55 <= value <= 125:
        raise SensorError("DS18B20 reading outside operating range")
    return value


def level_percent(distance_cm, empty_cm, full_cm):
    if not 2 <= full_cm < empty_cm <= 350:
        raise ValueError("Calibration must satisfy 2 <= full < empty <= 350 cm")
    level = 100 * (empty_cm - distance_cm) / (empty_cm - full_cm)
    return round(max(0.0, min(100.0, level)), 1)


class PiSensors:
    def __init__(self, tanks, adc_address):
        self.tanks = tanks
        self.adc_address = adc_address
        self.bus = None
        self.gpio = None
        self.pins = set()
        self.next_ping = 0.0

    def temperature(self, tank):
        rom = self.tanks[tank]["rom"]
        if not re.fullmatch(r"28-[0-9a-f]{12}", rom):
            raise SensorError("Configure the DS18B20 ROM ID for tank " + tank)
        path = Path("/sys/bus/w1/devices") / rom / "w1_slave"
        return parse_temperature(path.read_text(encoding="ascii"))

    def turbidity(self, tank):
        if self.bus is None:
            try:
                from smbus2 import SMBus
            except ImportError:
                from smbus import SMBus

            self.bus = SMBus(1)
        register = 0x10 + self.tanks[tank]["adc"]
        # Seeed Grove Base HAT raw ADC register protocol (12-bit).
        self.bus.write_byte(self.adc_address, register)
        raw = self.bus.read_word_data(self.adc_address, register)
        if not 0 <= raw <= 4095:
            raise SensorError("Grove ADC value outside 12-bit range")
        return raw

    def distance(self, tank):
        if self.gpio is None:
            import RPi.GPIO as gpio

            gpio.setmode(gpio.BCM)
            self.gpio = gpio
        gpio = self.gpio
        pin = self.tanks[tank]["gpio"]
        time.sleep(max(0, self.next_ping - time.monotonic()))
        self.pins.add(pin)
        gpio.setup(pin, gpio.OUT, initial=gpio.LOW)
        try:
            gpio.output(pin, gpio.HIGH)
            trigger_end = time.monotonic() + 0.000012
            while time.monotonic() < trigger_end:
                pass
        finally:
            gpio.output(pin, gpio.LOW)
            gpio.setup(pin, gpio.IN)
            self.next_ping = time.monotonic() + 0.060
        start = self._wait_for_level(pin, gpio.HIGH, 0.030)
        end = self._wait_for_level(pin, gpio.LOW, 0.030)
        distance = (end - start) * 17000  # 340 m/s; round trip
        if not 2 <= distance <= 350:
            raise SensorError("Ultrasonic distance outside 2–350 cm")
        return distance

    def _wait_for_level(self, pin, level, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.gpio.input(pin) == level:
                return time.monotonic()
        raise SensorError("Ultrasonic echo timeout")

    def level(self, tank):
        config = self.tanks[tank]
        return level_percent(self.distance(tank), config["empty"], config["full"])

    def close(self):
        try:
            if self.gpio is not None and self.pins:
                self.gpio.cleanup(list(self.pins))
        finally:
            if self.bus is not None:
                self.bus.close()
