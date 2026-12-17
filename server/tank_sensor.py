"""Validation for the Raspberry Pi payload on the existing wash sensor topic."""
from datetime import datetime
from math import isfinite


def validate_tank_reading(payload):
    tank = payload.get("tank_id")
    source = payload.get("source")
    if tank not in ("A", "B") or source not in ("mock", "real"):
        raise ValueError("Expected tank A/B and source mock/real")
    ts = payload.get("ts")
    if not isinstance(ts, str) or datetime.fromisoformat(ts).utcoffset() is None:
        raise ValueError("Expected an ISO 8601 timestamp with timezone")
    result = {"tank_id": tank, "source": source, "ts": ts}
    turbidity_key = "turbidity_raw" if "turbidity_raw" in payload else "turbidity_pct"
    limits = [(turbidity_key, 0, 4095 if turbidity_key == "turbidity_raw" else 100)]
    if turbidity_key == "turbidity_raw" and "turbidity_pct" in payload:
        limits.append(("turbidity_pct", 0, 100))
    if "distance_cm" in payload:
        limits.append(("distance_cm", 2, 350))
    for key, low, high in [("temp_c", -55, 125), ("level_pct", 0, 100)] + limits:
        if key not in payload:
            raise ValueError("Missing " + key)
        value = payload[key]
        if value is not None:
            if type(value) not in (int, float) or not low <= value <= high or not isfinite(value):
                raise ValueError("Invalid " + key)
            if key == "turbidity_raw" and type(value) is not int:
                raise ValueError("ADC counts must be integers")
        result[key] = value
    return result
