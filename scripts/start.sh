#!/bin/sh
# OC Tunneled Notifier - loader of the service (Python, standard library). Apprise is started only to send.
set -eu
PLUGIN_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
# shellcheck source=/dev/null
. "$PLUGIN_DIR/scripts/env.sh"
export OC_DATA_DIR="$DATA_DIR" OC_CONFIG_DIR="$CONFIG_DIR" OC_PY_SENDER="$VENV/bin/python" PYTHONDONTWRITEBYTECODE=1
exec "$BASE_PYTHON" "$PLUGIN_DIR/app/notifier.py"
