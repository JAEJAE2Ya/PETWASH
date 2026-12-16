#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
python_bin="${PETWASH_PYTHON:-python3}"
"$python_bin" -c 'import sys; sys.exit("Python 3.7 or newer is required" if sys.version_info < (3, 7) else 0)'
if ! "$python_bin" -m venv .venv; then
    echo 'Install python3-venv for the OS-provided Python, then retry.' >&2
    exit 1
fi
if ! .venv/bin/python -m pip install --prefer-binary -r requirements.txt; then
    echo 'If RPi.GPIO needs compiling, check that python3-dev and build-essential are available.' >&2
    exit 1
fi
if [[ ! -e .env ]]; then
    cp .env.example .env
    chmod 600 .env
fi
echo 'Ready. Edit pi_sensor/.env with your broker and sensor settings.'
