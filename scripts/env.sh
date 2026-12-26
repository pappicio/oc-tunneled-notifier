#!/bin/sh
# Sourced by the other scripts: where things are on the SBC.
# shellcheck disable=SC2034
PLUGIN_DIR="${OC_PLUGIN_DIR:-$PLUGIN_DIR}"
ON_SBC=1
BASE_PYTHON="$(command -v python3 || echo /usr/bin/python3)"
VENV="$HOME/opencreator_notifier_venv"
DATA_DIR="$HOME/printer_data/opencreator_notifier_data"
CONFIG_DIR="${OC_CONFIG_DIR:-$HOME/printer_data/config}"
MY_NAME=opencreatorsbc.local
APPRISE_VERSION="2.3.0"
