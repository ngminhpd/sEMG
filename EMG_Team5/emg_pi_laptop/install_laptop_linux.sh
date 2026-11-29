#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
python3 -m venv .venv-laptop
.venv-laptop/bin/python -m pip install --upgrade pip
.venv-laptop/bin/python -m pip install -r requirements-laptop.txt
printf '\nStart: bash run_laptop_linux.sh\n'
