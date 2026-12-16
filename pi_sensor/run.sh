#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
exec pi_sensor/.venv/bin/python -m pi_sensor.collect "$@"
