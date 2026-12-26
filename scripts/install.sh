#!/bin/sh
# OC Tunneled Notifier - run by oc-plugin on the SBC.   install.sh [--update]   An update asks nothing.
set -eu
PLUGIN_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
if ( : < /dev/tty > /dev/tty ) 2>/dev/null; then TTY=1; else TTY=0; fi
# oc-plugin shows the output of the scripts only at the end: what must be seen now goes to the terminal
say() { if [ "$TTY" = 1 ]; then printf '%s\n' "$*" > /dev/tty; [ ! -t 1 ] || return 0; fi; printf '%s\n' "$*"; }

if [ -d /usr/data/opencreator ]; then
    say "ERROR: this is the printer, and this plugin is for the SBC. On the printer:"
    say "  oc-plugin install https://github.com/pappicio/opencreator_notifier"
    exit 1
fi
[ "$(id -u)" != 0 ] || { say "ERROR: log in as the normal user (for example pi), not as root."; exit 1; }
for d in "$(dirname -- "${OC_PLUGIN_DIR:-$PLUGIN_DIR}")" "$HOME/printer_data/plugins" "$HOME/opencreator-plugins"; do
    if [ -f "$d/opencreator_notifier/opencreator-plugin.json" ]; then
        say "ERROR: the notifier made for the printer is installed on this SBC. Remove it first (the settings are kept):"
        say "  oc-plugin remove opencreator_notifier --keep-data"
        exit 1
    fi
done
# shellcheck source=/dev/null
. "$PLUGIN_DIR/scripts/env.sh"
"$BASE_PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { say "ERROR: Python 3.9 or newer is needed."; exit 1; }

# One notifier is enough: with the one of the printer installed, this one is not. An update only says it.
one_only() {
    OTHER="$("$BASE_PYTHON" -I "$PLUGIN_DIR/app/other_notifier.py" opencreator_notifier ${2:+"$2"} 2>/dev/null)" || return 0
    if [ "$1" = --update ]; then
        say "NOTE: the printer ($OTHER) has its own notifier too. One is enough: remove one of the two."
        return 0
    fi
    say "STOP: the notifier is already installed on the printer ($OTHER), and one is enough. Nothing was installed here."
    say "That one works in SoC and in tunneled mode; this one works in tunneled mode only. To use this one instead:"
    say "  on the printer:  oc-plugin remove opencreator_notifier"
    say "  on the SBC:      oc-plugin install https://github.com/pappicio/oc-tunneled-notifier"
    exit 1
}
[ "${1:-}" = --update ] || say "Looking for a notifier on the printer..."
one_only "${1:-}"

# the question first, then everything that takes time
if [ "${1:-}" != --update ]; then
    A="$(mktemp)"
    sh "$PLUGIN_DIR/scripts/apprise_setup.sh" --ask "$A" || { rm -f "$A"; exit 1; }
    OC_APPRISE="$(sed -n 1p "$A")"; OC_APPRISE_ASKED="$(sed -n 2p "$A")"; rm -f "$A"
    export OC_APPRISE OC_APPRISE_ASKED
fi

say "[1/4] The printer and the SBC: mDNS, API Server, Mode Monitor"
OC_PEER_OUT="$(mktemp)"; export OC_PEER_OUT       # its answers
sh "$PLUGIN_DIR/scripts/oc-peer.sh" sbc "${1:-}" || true
PEER_IP="$(sed -n 's/^HOST=//p' "$OC_PEER_OUT")"; rm -f "$OC_PEER_OUT"
[ "${1:-}" = --update ] || one_only "" "$PEER_IP"   # again, with the address just given for the printer

say "[2/4] Settings folder: $DATA_DIR"
mkdir -p "$DATA_DIR"
chmod 700 "$DATA_DIR"
"$BASE_PYTHON" -I "$PLUGIN_DIR/app/sbc_local.py" "$CONFIG_DIR" "${OC_KLIPPER_DIR:-$HOME/klipper}"
command -v unix_chkpwd >/dev/null 2>&1 || [ -x /usr/sbin/unix_chkpwd ] || [ -x /sbin/unix_chkpwd ] ||
    say "WARNING: unix_chkpwd not found (package libpam-modules-bin): nobody can log in to the web page."

say "[3/4] Apprise"
sh "$PLUGIN_DIR/scripts/apprise_setup.sh" ${1:+"$1"}

say "[4/4] Menu of Mainsail"
NAVI="$CONFIG_DIR/.theme/navi.json" NAVI_HOST="$MY_NAME" "$BASE_PYTHON" -I "$PLUGIN_DIR/scripts/oc_navi.py" add "OC Notifier" 8888 "/" \
    "M12,8A4,4 0 1,0 12,16A4,4 0 1,0 12,8M12,2A10,10 0 1,0 12,22A10,10 0 0,0 12,2Z" 91 || true

say "Done. Web page: http://$MY_NAME:8888/   Log in with the user $(id -un)."
