"""Notifications of the other plugins: POST /api/plugin-event (docs/PLUGIN_API.md)."""
import base64
import binascii
import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request

from net import resolve
from printer import address as printer_address

logger = logging.getLogger("opencreator.notifier")
MAX_PLUGINS = 50
RATE, RATE_SECONDS = 6, 60          # notifications of one plugin
QUEUE = 8                           # waiting, all plugins
IMAGE_MAX = 2 * 1024 * 1024
TRUST_TTL = 60


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def store_image(data):
    """JPEG or PNG bytes -> private temporary file."""
    if len(data) > IMAGE_MAX:
        raise ValueError("Image larger than 2 MB")
    if data[:3] == b"\xff\xd8\xff":
        ext = ".jpg"
    elif data[:8] == b"\x89PNG\r\n\x1a\n":
        ext = ".png"
    else:
        raise ValueError("Image is not JPEG or PNG")
    fd, path = tempfile.mkstemp(prefix="opencreator-notifier-plugin-", suffix=ext)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def image_file(path, folders):
    """Copied now: the plugin may delete its file right after the call."""
    real = os.path.realpath(path)
    if not any(real.startswith(os.path.realpath(d) + os.sep) for d in folders):
        raise ValueError("Image must be in ~/printer_data or /tmp")
    if not os.path.isfile(real):
        raise ValueError("Image not found")
    if os.path.getsize(real) > IMAGE_MAX:
        raise ValueError("Image larger than 2 MB")
    try:
        with open(real, "rb") as f:
            return store_image(f.read())
    except OSError:
        raise ValueError("Image not readable")


def image_base64(text):
    try:
        return store_image(base64.b64decode(re.sub(r"\s+", "", text), validate=True))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 image" if isinstance(exc, binascii.Error) else str(exc))


class PluginEvents:
    """deliver(message, title, attachment, photo) -> True if a picture went with the message; it owns the attachment."""

    def __init__(self, get_config, change_config, deliver, moonraker, folders):
        self.get_config, self.change_config, self.deliver = get_config, change_config, deliver
        self.moonraker, self.folders = moonraker, folders
        self.lock = threading.Lock()
        self.sending = threading.Lock()         # one Apprise at a time for plugins
        self.stats, self.queued = {}, 0
        self.trust_lock = threading.Lock()
        self.trust, self.trust_at = [], None

    # ---- who may call: this SBC, the printer (OC Spaghetti runs there), and whoever Moonraker trusts

    def _fetch_trust(self):
        try:
            with urllib.request.urlopen(self.moonraker() + "/server/config", timeout=5) as r:
                auth = json.load(r)["result"]["config"].get("authorization") or {}
        except Exception as exc:
            logger.warning("Trusted clients not available from Moonraker: %s", exc)
            return []
        clients = auth.get("trusted_clients")
        if auth.get("force_logins") or not clients:      # Moonraker itself does not rely on the list
            return []
        return clients if isinstance(clients, list) else re.split(r"[,\s]+", str(clients).strip())

    def trusted(self, address):
        ip = ipaddress.ip_address(address)
        if ip.is_loopback:
            return True
        with self.trust_lock:
            now = time.monotonic()
            if self.trust_at is None or now - self.trust_at > TRUST_TTL:
                self.trust, self.trust_at = self._fetch_trust(), now
            entries = list(self.trust)
        for entry in entries:
            entry = str(entry).strip()
            try:
                if ip in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                if entry and "/" not in entry and resolve(entry) == str(ip):
                    return True
        return printer_address() == str(ip)

    # ---- the list of known plugins

    def _register(self, source):
        """True if enabled. New plugins are remembered, and start enabled."""
        def add(config):
            known = config.get("plugin_sources")
            if not isinstance(known, dict):
                known = config["plugin_sources"] = {}
            if source in known:
                return False
            if len(known) >= MAX_PLUGINS:
                raise Refused(400, "Too many plugins registered")
            known[source] = {"enabled": True}
            logger.info("New plugin registered: %s", source)
            return True
        self.change_config(add)
        config = self.get_config()
        return bool(config["plugin_sources"][source].get("enabled", True)) and bool(config.get("enable_plugins", True))

    def set(self, source, enabled):
        """enabled None: forget it. False if unknown."""
        found = []

        def change(config):
            known = config.get("plugin_sources") or {}
            if source not in known:
                return False
            found.append(True)
            if enabled is None:
                del known[source]
            else:
                known[source] = {"enabled": bool(enabled)}
            return True
        self.change_config(change)
        if found and enabled is None:
            with self.lock:
                self.stats.pop(source, None)
        return bool(found)

    def enable_all(self, enabled):
        def change(config):
            config["enable_plugins"] = bool(enabled)
            return True
        self.change_config(change)

    def view(self):
        config = self.get_config()
        out = []
        for source, item in (config.get("plugin_sources") or {}).items():
            row = {"id": source, "enabled": bool(item.get("enabled", True)), "count": 0, "last": 0}
            with self.lock:
                stat = self.stats.get(source)
                if stat:
                    row.update(count=stat["count"], last=int(stat["last"]), **stat["shown"])
            out.append(row)
        return {"ok": True, "enabled": bool(config.get("enable_plugins", True)), "plugins": out}

    def _note(self, source, seq, **values):
        """Results come later: noted only while that notification is still the last of its plugin."""
        with self.lock:
            stat = self.stats.get(source)
            if stat and stat["seq"] == seq:
                stat["shown"].update(values)

    # ---- one notification

    def handle(self, data, local, available):
        """available: None, or why nothing can be sent now ("no_services", "service_off")."""
        if not isinstance(data, dict):
            raise Refused(400, "Invalid plugin event")

        def text(key):
            return data[key] if isinstance(data.get(key), str) else ""
        source, message, macro = text("source"), text("message").strip()[:1000], text("macro").strip()[:200]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", source):
            raise Refused(400, "Invalid source: use the plugin id (letters, digits, _ and -, max 64)")
        if not message:
            raise Refused(400, "Message is required")
        if not self._register(source):
            return {"ok": True, "accepted": False, "reason": "disabled"}

        now, seq = time.monotonic(), None
        with self.lock:
            stat = self.stats.setdefault(source, {"times": [], "count": 0, "last": 0, "seq": 0, "shown": {}})
            stat["times"] = [t for t in stat["times"] if now - t < RATE_SECONDS]
            if len(stat["times"]) >= RATE or (not available and self.queued >= QUEUE):
                logger.warning("Plugin notification dropped (rate limit): %s", source)
                raise Refused(429, "Too many notifications, retry later")
            stat["times"].append(now)
            if not available:
                self.queued += 1
                stat["count"] += 1
                stat["last"] = time.time()
                seq = stat["seq"] = stat["seq"] + 1
                stat["shown"] = {"macro": macro, "macro_state": "running"} if macro else {}

        if macro:       # first, and also when nobody receives the message
            threading.Thread(target=self._macro, args=(source, seq, macro), daemon=True).start()
        if available:
            return {"ok": True, "accepted": False, "reason": available}

        title = re.sub(r"[\r\n]", " ", text("title").strip() or source)[:80]
        attachment, photo, problem = None, False, ""
        image = text("image")
        try:            # a bad image never blocks the message
            if text("image_base64"):
                attachment = image_base64(text("image_base64"))
            elif image == "camera" or (not image and data.get("photo") is True):
                photo = True
            elif image and not local:
                raise ValueError("Image paths are local only: use image_base64")
            elif image:
                attachment = image_file(image, self.folders)
        except (ValueError, OSError) as exc:
            problem = str(exc)
            logger.warning("Plugin %s: %s", source, problem)
        pictured = bool(attachment or photo)
        shown = {"title": title, "message": message, "photo": "sending" if pictured else "failed" if problem else "none"}
        if problem:
            shown["photo_error"] = problem
        self._note(source, seq, **shown)
        threading.Thread(target=self._send, args=(source, seq, message, title, attachment, photo), daemon=True).start()
        logger.info("Plugin notification queued: %s", source)
        reply = {"ok": True, "accepted": True, "image": pictured}
        if problem:
            reply["image_error"] = problem
        return reply

    def _send(self, source, seq, message, title, attachment, photo):
        sent = False
        try:
            with self.sending:
                sent = self.deliver(message, title, attachment, photo)
        except Exception:
            logger.exception("Plugin notification failed: %s", source)
        finally:
            with self.lock:
                self.queued -= 1
            if attachment or photo:
                self._note(source, seq, photo="sent" if sent else "failed")

    def _macro(self, source, seq, macro):
        """Passed as it is to Moonraker."""
        logger.info("Plugin macro: %s", macro)
        try:
            request = urllib.request.Request(
                self.moonraker() + "/printer/gcode/script", data=json.dumps({"script": macro}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=120):
                pass
            self._note(source, seq, macro_state="accepted")
        except urllib.error.HTTPError as exc:
            logger.warning("Plugin macro %s: HTTP Error %d", macro, exc.code)
            self._note(source, seq, macro_state="failed", macro_error="HTTP Error %d" % exc.code)
        except OSError as exc:
            logger.warning("Plugin macro %s: %s", macro, exc)
            self._note(source, seq, macro_state="failed", macro_error=str(exc))
