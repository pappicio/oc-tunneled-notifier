#!/bin/sh
# Removes the menu entry and Apprise's Python environment. The settings stay in ~/printer_data/opencreator_notifier_data.
set -eu
PLUGIN_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
# shellcheck source=/dev/null
. "$PLUGIN_DIR/scripts/env.sh"
NAVI="$CONFIG_DIR/.theme/navi.json" NAVI_HOST="$MY_NAME" "$BASE_PYTHON" -I "$PLUGIN_DIR/scripts/oc_navi.py" remove "OC Notifier" 8888 "/" "" 91 || true
if [ -d "$VENV" ] && [ ! -L "$VENV" ]; then rm -rf "$VENV"; fi
echo "Settings kept in $DATA_DIR"
