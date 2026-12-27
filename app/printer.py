"""Where Klipper runs now: on this SBC (tunneled mode) or on the printer (SoC mode). The API Server of the printer knows
the mode; while it does not answer (printer off, restarting) the last answer stays."""
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request

from net import resolve

logger = logging.getLogger("opencreator.notifier")
NAME = os.environ.get("OC_PRINTER_HOST") or "opencreatorsoc.local"
MODE_MONITOR = os.path.expanduser("~/printer_data/config/config.json")
API_PORT = int(os.environ.get("OC_PRINTER_API_PORT") or 8765)
MOONRAKER_PORT = int(os.environ.get("OC_PRINTER_MOONRAKER_PORT") or 7125)
NOTIFIER_PORT = int(os.environ.get("OC_PRINTER_NOTIFIER_PORT") or 8888)
MODE_SECONDS = 5
NOTIFIER_SECONDS = 60
FIRST_ANSWER = 20           # at the start: how long to wait for the mode, then tunneled


def address():
    """IPv4 of the printer: its name, else the address saved by the Mode Monitor. None if unknown."""
    ip = resolve(NAME)
    if ip:
        return ip
    try:
        with open(MODE_MONITOR, encoding="utf-8") as f:
            saved = str(json.load(f).get("creator_ip") or "").strip()
    except (OSError, ValueError, AttributeError):
        return None
    return resolve(saved) if saved else None


class Printer:
    def __init__(self, own_moonraker):
        self.own = own_moonraker
        self.known = threading.Event()
        self.soc = False
        self.other = False          # the printer has its own notifier
        self.other_at = None

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="printer-mode").start()

    def mode(self):
        return "soc" if self.soc else "tunneled"

    def moonraker(self):
        """URL of the Moonraker in use, by IP."""
        if not self.soc:
            return self.own
        return "http://%s:%d" % (address() or NAME, MOONRAKER_PORT)

    def api(self):
        """URL of the API Server of the printer, None if the address is unknown."""
        ip = address()
        return "http://%s:%d" % (ip, API_PORT) if ip else None

    def quiet(self):
        """SoC mode, and the printer has its own notifier: two would send everything twice."""
        return self.soc and self.other

    def _get(self, port, path):
        ip = address()
        if not ip:
            return None
        try:
            with urllib.request.urlopen("http://%s:%d%s" % (ip, port, path), timeout=4) as r:
                data = json.load(r)
            return data if isinstance(data, dict) else None
        except urllib.error.HTTPError as exc:
            return {"http": exc.code}
        except (OSError, ValueError):
            return None

    def check(self):
        mode = (self._get(API_PORT, "/api/status") or {}).get("mode")
        if mode == "soc":
            now = time.monotonic()
            if not self.soc or self.other_at is None or now - self.other_at > NOTIFIER_SECONDS:
                host = self._get(NOTIFIER_PORT, "/api/host") or {}
                # 401: a version older than 0.9, without that page
                self.other = host.get("host") == "printer" or host.get("http") == 401
                self.other_at = now
        if mode in ("soc", "tunneled"):
            if (mode == "soc") != self.soc or not self.known.is_set():
                logger.info("Printer in %s mode%s", mode, ": it has its own notifier, this one keeps quiet"
                            if mode == "soc" and self.other else "")
            self.soc = mode == "soc"
            self.known.set()

    def _loop(self):
        while True:
            try:
                self.check()
            except Exception:
                logger.exception("Could not check the mode of the printer")
            time.sleep(MODE_SECONDS)
