#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
exec "${EMG_WEB_PYTHON:-python3}" -m emgweb.server "$@"
