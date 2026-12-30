#!/usr/bin/env python3
"""OpenCreator Notifier for the SBC, for prints in tunneled and in SoC mode: web page and API on port 8888, Moonraker monitor, macros,
notifications of the other plugins. Standard library only; Apprise runs in a child process, or on another machine."""
import base64
import hmac
import ipaddress
import json
import logging
import os
import pwd
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler

from apprise_choice import valid_address
from apprise_sender import local_available, send_to_all
from happyscreen import ask as ask_printer
from macro_manager import delete_custom_macro, read_custom_macros, save_custom_macros, scan_existing_macros
from macro_sync import Bridge, Moonraker, pending, printer_macros, push
from net import by_ip
from plugin_events import PluginEvents, Refused
from printer import API_PORT, FIRST_ANSWER, Printer, address as printer_address
from provider_manager import get_provider_definitions, validate_service
from screen import PAGE, Screen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRINTER_DATA = os.path.expanduser("~/printer_data")
DATA = os.environ.get("OC_DATA_DIR") or os.path.join(PRINTER_DATA, "opencreator_notifier_data")
CONFIG_DIR = os.environ.get("OC_CONFIG_DIR") or os.path.join(PRINTER_DATA, "config")
LOG_FILE = os.environ.get("OC_LOG_FILE") or "/tmp/opencreator-notifier.log"
CONFIG_FILE = os.path.join(DATA, "config.json")
SECRETS_FILE = os.path.join(DATA, "moonraker.secrets")
MONITOR_STATE_FILE = os.path.join(DATA, "monitor-state.json")
LANG_DIR = os.path.join(ROOT, "web", "languages")
USER_LANG_DIR = os.path.join(DATA, "languages")      # uploaded from the page: outside the git folder, updates leave them alone
MOONRAKER = (os.environ.get("OC_MOONRAKER_URL") or "http://127.0.0.1:7125").rstrip("/")
WEB_HOST = "0.0.0.0"
WEB_PORT = int(os.environ.get("OC_WEB_PORT") or 8888)
SESSION_TTL = 30 * 60
BODY_MAX = 256 * 1024
PLUGIN_BODY_MAX = 3 * 1024 * 1024

_sessions = {}
_sessions_lock = threading.RLock()
_networks = ([], 0.0)


def discover_allowed_networks():
    """Networks of this SBC, read again every minute."""
    global _networks
    if _networks[0] and time.monotonic() - _networks[1] < 60:
        return _networks[0]
    networks = [ipaddress.ip_network("127.0.0.0/8")]
    try:
        output = subprocess.check_output(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                                         stderr=subprocess.DEVNULL, universal_newlines=True, timeout=3)
        for match in re.finditer(r"\binet\s+(\d+\.\d+\.\d+\.\d+/\d+)", output):
            network = ipaddress.ip_interface(match.group(1)).network
            if network not in networks:
                networks.append(network)
    except Exception:
        logger.exception("Could not discover local IPv4 networks")
    _networks = (networks, time.monotonic())
    return networks


def verify_credentials(username, password):
    """The service is not root: PAM's own helper checks the password, only of the user the service runs as."""
    if not 0 < len(username) <= 64 or not 0 < len(password) <= 1024 or "\0" in username + password:
        return False
    if username != pwd.getpwuid(os.getuid()).pw_name:
        return False
    for helper in ("/usr/sbin/unix_chkpwd", "/sbin/unix_chkpwd"):
        if os.access(helper, os.X_OK):
            try:
                return subprocess.run([helper, username, "nullok"], input=password.encode("utf-8") + b"\0",
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15).returncode == 0
            except (OSError, subprocess.SubprocessError):
                logger.exception("Password check failed")
                return False
    logger.error("unix_chkpwd not found: nobody can log in")
    return False


def get_session(cookie_header):
    for item in (cookie_header or "").split(";"):
        key, sep, value = item.strip().partition("=")
        if sep and key == "oc_opencreator_notifier":
            token = value
            break
    else:
        return None

    now = time.time()
    with _sessions_lock:
        session = _sessions.get(token)
        if not session:
            return None
        if now - session["last"] > SESSION_TTL:
            _sessions.pop(token, None)
            return None
        session["last"] = now
        return session["username"]

os.makedirs(DATA, exist_ok=True)

logger = logging.getLogger("opencreator.notifier")
logger.setLevel(logging.INFO)
handler = RotatingFileHandler(
    LOG_FILE,
    maxBytes=1024 * 1024,
    backupCount=3
)
handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
logger.addHandler(handler)

config_lock = threading.RLock()
macro_lock = threading.Lock()
config = {
    "services": [],
    "name": "Creator 5",
    "snapshot_url": "http://opencreatorsoc.local:8080/?action=snapshot",     # the camera is on the printer
    "apprise_server": "",
    "event_screenshots": {
        "printer_started": False,
        "started": True,
        "paused": True,
        "resumed": True,
        "complete": True,
        "error": True,
        "cancelled": True
    },
    "enable_service": True,
    "events": {
        "printer_started": True,
        "started": True,
        "paused": True,
        "resumed": True,
        "complete": True,
        "error": True,
        "cancelled": True
    },
    "progress_percent": 0,
    "progress_screenshot": False,
    "poll_interval": 3,
    "macro_preferences": {},
    "enable_plugins": True,
    "plugin_sources": {},
    "web_refresh_interval": 3,
    "language": "en"
}

state_lock = threading.Lock()
printer_state = {
    "connection": "Starting",
    "state": "unknown",
    "filename": "",
    "progress": 0,
    "message": "",
    "last_event": "None"
}


def load_config():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        with config_lock:
            legacy_send_photos = bool(saved.get("send_photos", True))
            event_keys = (
                "printer_started", "started", "paused",
                "resumed", "complete", "error", "cancelled"
            )
            old_screenshots = saved.get("event_screenshots", {})
            if not isinstance(old_screenshots, dict):
                old_screenshots = {}

            migrated_screenshots = {}
            for key in event_keys:
                default = False if key == "printer_started" else legacy_send_photos
                migrated_screenshots[key] = bool(
                    old_screenshots.get(key, default)
                )

            saved.pop("send_photos", None)
            saved["event_screenshots"] = migrated_screenshots
            config.update(saved)

            event_values = config.get("events", {})
            if not isinstance(event_values, dict):
                event_values = {}
            config["events"] = {
                key: bool(event_values.get(key, True))
                for key in event_keys
            }

            for key in event_keys:
                if not config["events"][key]:
                    config["event_screenshots"][key] = False

            save_config()
    except FileNotFoundError:
        save_config()
    except Exception:
        logger.exception("Could not load configuration")


def save_config():
    with config_lock:
        write_private(CONFIG_FILE, json.dumps(config, indent=2))


def write_private(path, text):
    tmp = path + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def change_config(change):
    """change(config) -> True if it has to be saved."""
    with config_lock:
        if change(config):
            save_config()


def relay_token():
    """Shared with klippy/oc_notifier.py, created once."""
    try:
        with open(SECRETS_FILE, "r", encoding="utf-8") as f:
            token = json.load(f)["opencreator_notifier"]["_relay_token"]
        if isinstance(token, str) and len(token) >= 32:
            return token
    except (OSError, ValueError, KeyError, TypeError):
        pass
    token = secrets.token_hex(32)
    write_private(SECRETS_FILE, json.dumps({"opencreator_notifier": {"_relay_token": token}}))
    return token


def get_config():
    with config_lock:
        return json.loads(json.dumps(config))


def normalize_macro_preferences(raw):
    """Normalize macro preferences to one shared entry per command name."""
    if not isinstance(raw, dict):
        return {}

    result = {}
    items = sorted(raw.items(), key=lambda item: "@" in str(item[0]), reverse=True)

    for raw_key, value in items:
        name = str(raw_key).split("@", 1)[0].strip().upper()
        if not re.fullmatch(r"[A-Z0-9_][A-Z0-9_.-]{0,63}", name):
            continue
        if not isinstance(value, dict):
            continue
        result[name] = {
            "enabled": bool(value.get("enabled", True)),
            "notify": bool(value.get("notify", True)),
            "screenshot": bool(value.get("screenshot", False))
        }

    return result


def why_not_sending(cfg):
    """None when notifications can be sent."""
    if not cfg.get("enable_service", True):
        return "service_off"
    if not any(s.get("enabled", True) for s in cfg.get("services", [])):
        return "no_services"
    return None


printer = Printer(MOONRAKER)


def moonraker_query(moonraker):
    url = moonraker + (
        "/printer/objects/query?"
        "print_stats&display_status&virtual_sdcard&extruder&heater_bed"
    )
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=5) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload["result"]["status"]


def moonraker_server_info(moonraker):
    req = urllib.request.Request(moonraker + "/server/info")
    with urllib.request.urlopen(req, timeout=5) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload["result"]


def current_boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        logger.exception("Could not read system boot ID")
        return ""


def local_ip_address():
    try:
        output = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "scope", "global"],
            stderr=subprocess.DEVNULL,
            universal_newlines=True,
            timeout=3
        )
        for line in output.splitlines():
            fields = line.split()
            if "inet" in fields:
                address = fields[fields.index("inet") + 1].split("/", 1)[0]
                if not address.startswith("127."):
                    return address
    except Exception:
        logger.exception("Could not detect local IPv4 address")
    return "Unavailable"


def load_monitor_boot_id():
    try:
        with open(MONITOR_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        value = state.get("boot_id", "")
        return value if isinstance(value, str) else ""
    except FileNotFoundError:
        return ""
    except Exception:
        logger.exception("Could not read monitor state")
        return ""


def save_monitor_boot_id(boot_id):
    if not boot_id:
        return

    tmp = MONITOR_STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"boot_id": boot_id}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, MONITOR_STATE_FILE)
    except Exception:
        logger.exception("Could not save monitor state")
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass




def language_file(name):
    """An uploaded language comes before the one of the plugin."""
    uploaded = os.path.join(USER_LANG_DIR, name)
    return uploaded if os.path.isfile(uploaded) else os.path.join(LANG_DIR, name)


def language_names():
    names = set()
    for folder in (LANG_DIR, USER_LANG_DIR):
        if os.path.isdir(folder):
            names.update(name for name in os.listdir(folder) if name.endswith(".json"))
    return sorted(names)


def load_language_pack(code):
    code = str(code or "en")
    if not re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?", code):
        code = "en"

    path = language_file(code + ".json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            pack = json.load(f)
        if not isinstance(pack, dict):
            raise ValueError("Invalid language pack")
        return pack
    except Exception:
        if code != "en":
            return load_language_pack("en")
        raise


def notification_text(key, **values):
    cfg = get_config()
    try:
        pack = load_language_pack(cfg.get("language", "en"))
        template = pack["notifications"].get(key)
        if not isinstance(template, str):
            raise KeyError(key)
        return template.format(**values)
    except Exception:
        pack = load_language_pack("en")
        return pack["notifications"][key].format(**values)


def capture_snapshot(cfg):
    """Capture a temporary webcam image under /tmp."""
    snapshot_url = cfg.get("snapshot_url")
    if not snapshot_url:
        return None

    snapshot_path = None
    try:
        req = urllib.request.Request(by_ip(snapshot_url))
        with urllib.request.urlopen(req, timeout=8) as response:
            content_type = response.headers.get("Content-Type", "")
            data = response.read(2 * 1024 * 1024 + 1)

        if not content_type.startswith("image/") or len(data) > 2 * 1024 * 1024:
            logger.warning("Snapshot ignored: invalid type or size")
            return None

        snapshot_path = os.path.join(
            "/tmp",
            "opencreator-notifier-snapshot-" + uuid.uuid4().hex + ".jpg"
        )
        with open(snapshot_path, "xb") as image_file:
            image_file.write(data)
        os.chmod(snapshot_path, 0o600)
        return snapshot_path

    except Exception as exc:
        logger.warning("Could not retrieve webcam snapshot from %s: %s", snapshot_url, exc)
        if snapshot_path:
            try:
                os.unlink(snapshot_path)
            except OSError:
                pass
        return None


def deliver(message, subtitle=None, attachment=None, photo=False, service_ids=None, results=None):
    """Sends now. attachment: a temporary file, removed here. True if a picture went with the message. results: a list to fill."""
    try:
        cfg = get_config()
        if not cfg.get("enable_service", True):
            logger.info("Notification suppressed: the service is disabled")
            return False
        services = [s for s in cfg.get("services", []) if service_ids is None or s.get("id") in service_ids]
        if not services:
            logger.warning("Notification skipped: no services configured")
            return False
        if photo and not attachment:
            attachment = capture_snapshot(cfg)
        title = str(cfg.get("name", "")).strip() or "Creator 5"
        tag = "[SOC] " if printer.soc else "[Tunneled] "
        if subtitle:
            title += " - " + subtitle
        for result in send_to_all(services, title, tag + message, attachment, cfg.get("apprise_server", "")):
            if results is not None:
                results.append(result)
            if result["success"]:
                logger.info("Notification sent: %s", result["name"])
            else:
                logger.warning("Notification failed for %s: %s", result["name"], result["message"])
        return bool(attachment)
    finally:
        if attachment:
            try:
                os.unlink(attachment)
            except OSError:
                logger.warning("Could not remove temporary picture: %s", attachment)


def send_notification(message, photo=False, service_ids=None):
    deliver(message, photo=photo, service_ids=service_ids)


plugins = PluginEvents(get_config, change_config, deliver, printer.moonraker, (PRINTER_DATA, "/tmp"))


def screen_send(message, photo):
    results = []
    deliver(message, photo=photo, results=results)
    return results


def screen_status():
    with state_lock:
        return dict(printer_state)


with open(os.path.join(ROOT, "opencreator-plugin.json"), encoding="utf-8") as _f:
    VERSION = json.load(_f)["version"]
screen = Screen(get_config, change_config, screen_send, screen_status, lambda: notification_text("test_message"), VERSION,
                os.path.join(DATA, "screen.json"), printer_address, printer.moonraker, logger.info, threading.Event(), API_PORT)


def sync_macros():
    """Copies the custom macros to the printer. In tunneled mode its Moonraker is off: through its API Server, or later."""
    if not printer.soc:
        url = printer.api()
        if url and os.path.exists(os.path.join(CONFIG_DIR, "notifier", "notifier.cfg")) and Bridge(url).available():
            with macro_lock:
                result = push(CONFIG_DIR, DATA, Bridge(url))
            if result["status"] != "failed":
                return result
        return {"status": "later" if os.path.exists(os.path.join(CONFIG_DIR, "notifier", "notifier.cfg")) else "no_file",
                "changed": False}
    if printer.quiet():
        return None                 # the printer has its own notifier, with its own macros
    with macro_lock:
        return push(CONFIG_DIR, DATA, Moonraker(printer.moonraker()))


def macro_loop():
    """At every switch to SoC mode, then once a minute. In tunneled mode only what is not on the printer yet."""
    after = later = 0
    while True:
        try:
            if not printer.soc:
                after = 0
                if printer.known.is_set() and time.monotonic() >= later and pending(CONFIG_DIR, DATA):
                    later = time.monotonic() + 300
                    sync_macros()
            elif time.monotonic() >= after:
                result = sync_macros() or {}
                after = time.monotonic() + (15 if result.get("status") == "failed" else 60)
        except Exception:
            logger.exception("Custom macros not copied to the printer")
            after = time.monotonic() + 60
        time.sleep(5)


def existing_macros():
    """The macros of the Klipper in use."""
    if printer.soc:
        try:
            custom = {m["name"].casefold() for m in read_custom_macros(CONFIG_DIR)}
            return printer_macros(printer.moonraker(), custom)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return {"macros": [], "warnings": [{"file": "printer", "error": "Klipper of the printer not ready: %s" % exc}], "file_count": 0}
    return scan_existing_macros(CONFIG_DIR)


def set_status(**values):
    with state_lock:
        printer_state.update(values)


def send_event_notification(event_key, message):
    cfg = get_config()

    events = cfg.get("events", {})
    if not isinstance(events, dict) or not bool(events.get(event_key, True)):
        logger.info("Notification event disabled: %s", event_key)
        return False

    screenshots = cfg.get("event_screenshots", {})
    photo = bool(screenshots.get(event_key, False))
    send_notification(message, photo)
    return True


def monitor():
    previous_state = None
    previous_filename = ""
    last_progress = 0

    previous_moonraker_connected = None
    previous_klippy_state = None

    boot_id = current_boot_id()
    stored_boot_id = load_monitor_boot_id()
    boot_changed = bool(stored_boot_id and boot_id and stored_boot_id != boot_id)

    if not stored_boot_id and boot_id:
        save_monitor_boot_id(boot_id)

    was_dormant = False
    printer.known.wait(FIRST_ANSWER)
    soc = printer.soc
    failing = False

    while True:
        cfg = get_config()
        interval = max(2, min(30, int(cfg.get("poll_interval", 3))))

        if printer.soc != soc:          # Klipper moved to the other machine: its start there is a new start
            soc = printer.soc
            previous_state, previous_filename, last_progress = None, "", 0
            previous_moonraker_connected, previous_klippy_state = False, None

        quiet = printer.quiet()
        if quiet or not cfg.get("enable_service", True):
            if not was_dormant:
                logger.info("Monitoring suspended: %s", "the printer has its own notifier" if quiet else "the service is disabled")
            was_dormant = True

            previous_state = None
            previous_filename = ""
            last_progress = 0
            previous_moonraker_connected = None
            previous_klippy_state = None

            set_status(
                connection="On the printer" if quiet else "Disabled",
                state="unknown",
                filename="",
                progress=0,
                message=""
            )
            time.sleep(interval)
            continue

        if was_dormant:
            logger.info("Printer monitoring resumed")
            was_dormant = False

        try:
            moonraker = printer.moonraker()
            server_info = moonraker_server_info(moonraker)
            klippy_state = str(
                server_info.get("klippy_state", "unknown")
            ).lower()
            klippy_connected = bool(server_info.get("klippy_connected"))
            ready = klippy_connected and klippy_state == "ready"

            if ready:
                startup_event = (
                    boot_changed
                    or previous_moonraker_connected is False
                    or (
                        previous_klippy_state is not None
                        and previous_klippy_state != "ready"
                    )
                )

                if startup_event:
                    ip_address = (printer_address() if soc else None) or local_ip_address()
                    send_event_notification(
                        "printer_started",
                        notification_text("printer_started", ip=ip_address)
                    )
                    set_status(last_event="Printer started")
                    logger.info(
                        "Printer ready notification triggered; IP: %s",
                        ip_address
                    )

                    if boot_changed:
                        save_monitor_boot_id(boot_id)
                        boot_changed = False

                status = moonraker_query(moonraker)
                stats = status.get("print_stats", {})
                display = status.get("display_status", {})
                sdcard = status.get("virtual_sdcard", {})

                current = str(stats.get("state", "unknown")).lower()
                filename = stats.get("filename") or ""
                progress = int(max(
                    float(display.get("progress") or 0),
                    float(sdcard.get("progress") or 0)
                ) * 100)
                message = stats.get("message") or ""

                set_status(
                    connection="Connected",
                    state=current,
                    filename=filename,
                    progress=progress,
                    message=message
                )

                if previous_state is None:
                    previous_state = current
                    previous_filename = filename
                    last_progress = progress

                elif current == "printing" and (
                    previous_state != "printing" or filename != previous_filename
                ):
                    if previous_state == "paused":
                        send_event_notification(
                            "resumed",
                            notification_text("print_resumed", filename=filename)
                        )
                        set_status(last_event="Resumed")
                    else:
                        send_event_notification(
                            "started",
                            notification_text("print_started", filename=filename)
                        )
                        set_status(last_event="Print started")
                    last_progress = progress

                elif current == "paused" and previous_state != "paused":
                    send_event_notification(
                        "paused",
                        notification_text("print_paused", filename=filename)
                    )
                    set_status(last_event="Paused")

                elif current == "complete" and previous_state != "complete":
                    send_event_notification(
                        "complete",
                        notification_text("print_completed", filename=filename)
                    )
                    set_status(last_event="Completed")

                elif current == "error" and previous_state != "error":
                    send_event_notification(
                        "error",
                        notification_text(
                            "print_error",
                            filename=filename,
                            error=str(message)
                        )
                    )
                    set_status(last_event="Error")

                elif current == "cancelled" and previous_state != "cancelled":
                    send_event_notification(
                        "cancelled",
                        notification_text("print_cancelled", filename=filename)
                    )
                    set_status(last_event="Cancelled")

                threshold = int(cfg.get("progress_percent", 0))
                if (
                    current == "printing"
                    and threshold > 0
                    and progress > 0
                    and progress >= last_progress + threshold
                ):
                    send_notification(
                        notification_text(
                            "print_progress",
                            progress=progress,
                            filename=filename
                        ),
                        bool(cfg.get("progress_screenshot", False))
                    )
                    last_progress = (progress // threshold) * threshold

                previous_state = current
                previous_filename = filename

            else:
                set_status(connection="Connected", state="unknown")

            failing = False
            previous_moonraker_connected = True
            previous_klippy_state = klippy_state

        except Exception as exc:
            set_status(connection="Disconnected")
            if previous_moonraker_connected is not False or not failing:      # once, not at every try
                logger.warning("Moonraker of the %s does not answer: %s", "printer" if soc else "SBC", exc)
            failing = True
            previous_moonraker_connected = False

        time.sleep(interval)




def from_printer(handler):
    return handler.client_address[0] == printer_address()


def authenticate_relay(handler):
    """klippy/oc_notifier.py on this machine, or the module of the API Server on the printer (by its address)."""
    if not ipaddress.ip_address(handler.client_address[0]).is_loopback:
        return from_printer(handler)
    try:
        scheme, _, encoded = handler.headers.get("Authorization", "").partition(" ")
        name = base64.b64decode(encoded, validate=True).decode("utf-8").partition(":")[0]
        return scheme.lower() == "basic" and hmac.compare_digest(name.encode("utf-8"), relay_token().encode("utf-8"))
    except ValueError:
        return False


class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def parse_request(self):
        if not super().parse_request():
            return False
        try:
            address = ipaddress.ip_address(
                self.client_address[0].split("%", 1)[0]
            )
            allowed = any(
                address in network for network in discover_allowed_networks()
            )
        except ValueError:
            allowed = False

        if not allowed:
            self.send_error(403, "LAN access only")
            logger.warning("Blocked non-LAN client: %s", self.client_address[0])
            return False
        return True

    def log_message(self, fmt, *args):
        pass

    def send_json(self, data, status=200, headers=None):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def current_user(self):
        return get_session(self.headers.get("Cookie"))

    def require_auth(self):
        if not self.current_user():
            self.send_json({"error": "SSH login required"}, 401)
            return False
        return True

    def check_origin(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            return urllib.parse.urlparse(origin).netloc.lower() == (
                self.headers.get("Host", "").lower()
            )
        except Exception:
            return False

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= BODY_MAX:
            raise ValueError("Request too large")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        route = urllib.parse.urlsplit(self.path).path

        if route == "/api/session":
            username = self.current_user()
            if not username:
                return self.send_json({"error": "SSH login required"}, 401)
            return self.send_json({"ok": True, "username": username})

        if route == "/api/host":        # no login: the notifier of the printer asks it, to keep quiet in tunneled mode
            return self.send_json({"app": "opencreator_notifier", "host": "sbc"})

        if route == "/api/macro-watch":     # asked by the module on the printer: which macros it has to report
            if not from_printer(self) and not ipaddress.ip_address(self.client_address[0]).is_loopback:
                return self.send_json({"error": "Only for the printer"}, 403)
            preferences = normalize_macro_preferences(get_config().get("macro_preferences", {}))
            return self.send_json({"host": "sbc", "macros": sorted(
                name for name, p in preferences.items() if p.get("enabled") and p.get("notify"))})

        if route not in ("/", "/opencreator-logo.png") and not self.require_auth():
            return

        if route == "/":
            path = os.path.join(ROOT, "web", "index.html")
            try:
                with open(path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                self.send_error(404)
            return

        if route.startswith("/api/provider/") and route.endswith("/config"):
            parts = route.strip("/").split("/")
            if len(parts) != 4 or parts[0:2] != ["api", "provider"]:
                self.send_error(404)
                return
            provider_id = parts[2]
            provider = get_provider_definitions()
            if not any(item.get("id") == provider_id for item in provider):
                self.send_error(404)
                return
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            service_id = query.get("service_id", [""])[0]
            service = None
            if service_id:
                service = next((item for item in get_config().get("services", [])
                                if item.get("id") == service_id and
                                item.get("provider") == provider_id), None)
                if service is None:
                    self.send_error(404)
                    return
            self.send_json({
                "provider": next(item for item in provider if item.get("id") == provider_id),
                "service": ({"id": service.get("id"), "name": service.get("name"),
                             "settings": service.get("settings", {}),
                             "enabled": service.get("enabled", True)} if service else None)
            })
            return

        if route == "/opencreator-logo.png":
            path = os.path.realpath(os.path.join(ROOT, "web", "opencreator-logo.png"))
            web_dir = os.path.realpath(os.path.join(ROOT, "web"))
            if not path.startswith(web_dir + os.sep):
                self.send_error(403)
                return
            try:
                with open(path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                self.send_error(404)
            return

        if route.startswith("/providers/"):
            parts = route.strip("/").split("/")
            if len(parts) != 4 or parts[0] != "providers" or parts[2] != "web":
                self.send_error(404)
                return
            provider_id, filename = parts[1], parts[3]
            if not re.fullmatch(r"[a-z0-9_-]{1,40}", provider_id) or filename not in ("config.html", "config.css", "config.js"):
                self.send_error(404)
                return
            provider_dir = os.path.realpath(os.path.join(ROOT, "app", "providers", provider_id))
            path = os.path.realpath(os.path.join(provider_dir, "web", filename))
            if not path.startswith(provider_dir + os.sep):
                self.send_error(403)
                return
            content_types = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8"}
            try:
                with open(path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", content_types[os.path.splitext(path)[1]])
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                self.send_error(404)
            return

        if route == "/api/status":
            with state_lock:
                status = dict(printer_state)
            status.update(mode=printer.mode().upper(), host="sbc")
            self.send_json(status)
            return

        if route == "/api/providers":
            self.send_json({"providers": get_provider_definitions()})
            return

        if route == "/api/plugins":
            return self.send_json(plugins.view())

        if route == "/api/screen":
            return self.send_json(screen.for_web(screen.fresh()))

        if route == "/api/config":
            cfg = get_config()
            self.send_json({
                "services": [{"id": item.get("id"), "name": item.get("name"),
                              "provider": item.get("provider"),
                              "settings": item.get("settings", {}),
                              "enabled": item.get("enabled", True)}
                             for item in cfg.get("services", [])],
                "name": cfg.get("name", "Creator 5"),
                "snapshot_url": cfg.get("snapshot_url", ""),
                "apprise_server": cfg.get("apprise_server", ""),
                "apprise_local": local_available(),
                "enable_service": bool(cfg.get("enable_service", True)),
                "event_screenshots": {
                    key: bool(cfg.get("event_screenshots", {}).get(key, False))
                    for key in (
                        "printer_started", "started", "paused",
                        "resumed", "complete", "error", "cancelled"
                    )
                },
                "events": {
                    key: bool(cfg.get("events", {}).get(key, True))
                    for key in (
                        "printer_started", "started", "paused",
                        "resumed", "complete", "error", "cancelled"
                    )
                },
                "progress_percent": int(cfg.get("progress_percent", 0)),
                "progress_screenshot": bool(cfg.get("progress_screenshot", False)),
                "poll_interval": int(cfg.get("poll_interval", 3)),
                "web_refresh_interval": max(2, min(30, int(cfg.get("web_refresh_interval", 3)))),
                "language": cfg.get("language", "en")
            })
            return

        if route == "/api/macros/existing":
            macros = existing_macros()
            self.send_json({"macros": macros})
            return

        if route == "/api/macros/custom":
            macros = read_custom_macros(CONFIG_DIR)
            self.send_json({"macros": macros, "editable": True})
            return

        if route == "/api/macros/preferences":
            cfg = get_config()
            self.send_json({
                "preferences": normalize_macro_preferences(
                    cfg.get("macro_preferences", {})
                )
            })
            return

        if route == "/api/languages":
            items = []
            for filename in language_names():
                try:
                    with open(language_file(filename), encoding="utf-8") as f:
                        pack = json.load(f)
                    if (pack.get("version") != 2 or
                            not isinstance(pack.get("interface"), dict) or
                            not isinstance(pack.get("notifications"), dict)):
                        raise ValueError("Unsupported language pack schema")
                    items.append({
                        "code": pack["code"],
                        "name": pack["name"],
                        "native_name": pack["native_name"]
                    })
                except Exception:
                    logger.warning("Ignoring invalid language pack: %s", filename)
            self.send_json({"languages": items})
            return

        if route.startswith("/api/languages/") and route.endswith(".json"):
            code = route[len("/api/languages/"):-5]
            if not re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?", code):
                self.send_error(400)
                return
            path = language_file(code + ".json")
            try:
                with open(path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="' + code + '.json"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                self.send_error(404)
            return

        self.send_error(404)

    def do_POST(self):
        route = urllib.parse.urlsplit(self.path).path

        if not self.check_origin():
            return self.send_json({"error": "Invalid request origin"}, 403)

        if route == "/api/login":
            try:
                data = self.read_json()
                username = str(data.get("username", ""))
                password = str(data.get("password", ""))
            except Exception:
                return self.send_json({"error": "Invalid request"}, 400)

            if not verify_credentials(username, password):
                time.sleep(0.5)
                logger.warning("Failed login from %s for user %s",
                               self.client_address[0], username[:64])
                return self.send_json(
                    {"error": "Invalid SSH username or password"}, 401
                )

            token = uuid.uuid4().hex + uuid.uuid4().hex
            with _sessions_lock:
                _sessions[token] = {
                    "username": username,
                    "last": time.time()
                }

            logger.info("Login accepted from %s as %s",
                        self.client_address[0], username)
            return self.send_json(
                {"ok": True, "username": username},
                200,
                {"Set-Cookie":
                 "oc_opencreator_notifier=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d"
                 % (token, SESSION_TTL)}
            )

        if route == "/api/logout":
            token = ""
            for item in (self.headers.get("Cookie") or "").split(";"):
                key, sep, value = item.strip().partition("=")
                if sep and key == "oc_opencreator_notifier":
                    token = value
                    break
            with _sessions_lock:
                _sessions.pop(token, None)
            return self.send_json(
                {"ok": True},
                200,
                {"Set-Cookie":
                 "oc_opencreator_notifier=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"}
            )

        if route == "/api/plugin-event":
            return self.plugin_event()

        if route == "/api/macro-event":
            if not authenticate_relay(self):
                return self.send_json({"error": "Relay authentication failed"}, 401)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 16 * 1024:
                    raise ValueError("Invalid macro event size")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Invalid macro event")
                name = str(payload.get("name", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", name):
                    raise ValueError("Invalid macro name")

                preferences = normalize_macro_preferences(
                    get_config().get("macro_preferences", {})
                )
                pref = preferences.get(name.upper(), {})
                if pref.get("enabled") and pref.get("notify"):
                    threading.Thread(target=send_notification, daemon=True,
                                     args=("Macro executed: " + name, bool(pref.get("screenshot")))).start()
                return self.send_json({"ok": True})
            except ValueError as exc:
                return self.send_json({"error": str(exc)}, 400)
            except Exception:
                logger.exception("Macro notification relay failed")
                return self.send_json({"error": "Macro event processing failed"}, 500)

        if not self.require_auth():
            return

        try:
            if route == "/api/screen":
                return self.send_json(screen.for_web(screen.set(self.read_json())))

            if route == "/api/plugins":
                values = self.read_json()
                if "id" not in values and "enabled" in values:
                    plugins.enable_all(values["enabled"])
                elif "enabled" not in values or not plugins.set(str(values.get("id")), bool(values["enabled"])):
                    raise ValueError("Unknown plugin")
                return self.send_json(plugins.view())

            if route == "/api/languages":
                pack = self.read_json()
                code = pack.get("code", "")
                if not isinstance(code, str) or not re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?", code):
                    raise ValueError("Invalid language code")
                if not isinstance(pack.get("name"), str) or not pack["name"].strip():
                    raise ValueError("Language name is required")
                if not isinstance(pack.get("native_name"), str) or not pack["native_name"].strip():
                    raise ValueError("Native language name is required")
                if pack.get("version") != 2:
                    raise ValueError("Language pack version must be 2")

                interface = pack.get("interface")
                notifications = pack.get("notifications")

                if not isinstance(interface, dict) or not isinstance(notifications, dict):
                    raise ValueError("Interface and notifications objects are required")

                if any(not isinstance(k, str) or not isinstance(v, str)
                       for section in (interface, notifications)
                       for k, v in section.items()):
                    raise ValueError("Translation keys and values must be strings")

                with open(os.path.join(LANG_DIR, "en.json"), "r", encoding="utf-8") as f:
                    reference = json.load(f)

                # texts may be missing (they are shown in English) or be of another version
                if not set(interface) & set(reference["interface"]):
                    raise ValueError("This is not a language of the notifier")

                for key in set(reference["notifications"]) & set(notifications):
                    expected = sorted(re.findall(
                        r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}",
                        reference["notifications"][key]
                    ))
                    actual = sorted(re.findall(
                        r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}",
                        notifications[key]
                    ))
                    if expected != actual:
                        raise ValueError("Invalid notification placeholders: " + key)
                os.makedirs(USER_LANG_DIR, exist_ok=True)
                target = os.path.join(USER_LANG_DIR, code + ".json")
                temporary = target + ".tmp"
                with open(temporary, "w", encoding="utf-8") as f:
                    json.dump(pack, f, ensure_ascii=False, indent=2)
                os.chmod(temporary, 0o644)
                os.replace(temporary, target)
                self.send_json({"ok": True, "code": code})
                return

            if route.startswith("/api/provider/") and route.endswith("/config"):
                parts = route.strip("/").split("/")
                if len(parts) != 4 or parts[0:2] != ["api", "provider"]:
                    self.send_error(404)
                    return
                provider_id = parts[2]
                values = self.read_json()
                service_name = str(values.get("name", "")).strip()[:80]
                settings = values.get("settings", {})
                service_id = str(values.get("service_id", "")).strip()
                if not service_name:
                    raise ValueError("Service name is required")
                if not isinstance(settings, dict):
                    raise ValueError("Invalid provider settings")
                clean_settings, url = validate_service(provider_id, settings)
                with config_lock:
                    services = list(config.get("services", []))
                    if service_id:
                        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", service_id):
                            raise ValueError("Invalid service ID")
                        index = next((i for i, item in enumerate(services)
                                      if item.get("id") == service_id and
                                      item.get("provider") == provider_id), None)
                        if index is None:
                            raise ValueError("Service not found")
                        enabled = bool(values.get("enabled", services[index].get("enabled", True)))
                        services[index] = {"id": service_id, "name": service_name,
                                           "provider": provider_id, "settings": clean_settings,
                                           "url": url, "enabled": enabled}
                    else:
                        if len(services) >= 20:
                            raise ValueError("A maximum of 20 notification services is supported")
                        service_id = uuid.uuid4().hex
                        services.append({"id": service_id, "name": service_name,
                                         "provider": provider_id, "settings": clean_settings,
                                         "url": url, "enabled": bool(values.get("enabled", True))})
                    config["services"] = services
                    save_config()
                self.send_json({"ok": True, "service_id": service_id})
                return

            if route == "/api/macros/preferences":
                values = self.read_json()
                name = str(values.get("name", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", name):
                    raise ValueError("Invalid macro name")
                supplied = values.get("preferences")
                if not isinstance(supplied, dict):
                    raise ValueError("Invalid macro preferences")

                name_key = name.upper()
                clean = {
                    "enabled": bool(supplied.get("enabled", True)),
                    "notify": bool(supplied.get("notify", True)),
                    "screenshot": bool(supplied.get("screenshot", False))
                }
                with config_lock:
                    preferences = normalize_macro_preferences(
                        config.get("macro_preferences", {})
                    )
                    preferences[name_key] = clean
                    config["macro_preferences"] = preferences
                    save_config()

                self.send_json({
                    "ok": True,
                    "preferences": get_config().get("macro_preferences", {})
                })
                return

            if route == "/api/macros/sync":
                return self.send_json({"sbc": sync_macros()})

            if route == "/api/macros/custom":
                values = self.read_json()
                macros = values.get("macros")
                if not isinstance(macros, list):
                    raise ValueError("Macros must be a list")
                before = {m["name"].upper() for m in read_custom_macros(CONFIG_DIR)}
                save_custom_macros(CONFIG_DIR, macros)
                active_keys = {
                    str(item.get("name", "")).strip().upper()
                    for item in macros if isinstance(item, dict)
                }
                existing_keys = {
                    str(item.get("name", "")).strip().upper()
                    for item in scan_existing_macros(CONFIG_DIR).get("macros", [])
                }
                with config_lock:
                    preferences = normalize_macro_preferences(
                        config.get("macro_preferences", {})
                    )
                    gone = before - active_keys - existing_keys     # only of the macros deleted now: others can be on the printer
                    config["macro_preferences"] = {
                        key: value for key, value in preferences.items()
                        if key not in gone
                    }
                    save_config()
                self.send_json({"ok": True, "macros": read_custom_macros(CONFIG_DIR), "sbc": sync_macros()})
                return

            if route == "/api/config":
                values = self.read_json()
                services = values.get("services", get_config().get("services", []))

                if not isinstance(services, list) or len(services) > 20:
                    raise ValueError("Services must be a list containing at most 20 entries")

                server = get_config().get("apprise_server", "")
                if "apprise_server" in values:
                    wanted = str(values["apprise_server"] or "").strip()
                    if wanted.lower().startswith("https://"):
                        raise ValueError("Apprise server: only http:// addresses, on your own network")
                    new = valid_address(wanted) if wanted else ""
                    if new is None:
                        raise ValueError("Invalid Apprise server address (example: http://192.168.1.50:8000)")
                    if server and not new and not local_available():
                        raise ValueError("Apprise is not installed on this machine: run scripts/apprise_setup.sh first")
                    server = new

                clean_services = []
                seen_ids = set()

                for item in services:
                    if not isinstance(item, dict):
                        raise ValueError("Invalid service entry")

                    service_id = str(item.get("id", "")).strip()
                    service_name = str(item.get("name", "")).strip()[:80]
                    provider = str(item.get("provider", "")).strip().lower()[:40]
                    settings = item.get("settings", {})
                    if not isinstance(settings, dict):
                        raise ValueError("Invalid provider settings")

                    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", service_id):
                        raise ValueError("Invalid service ID")
                    if service_id in seen_ids:
                        raise ValueError("Duplicate service ID")
                    if not provider or not service_name:
                        raise ValueError("Service name and provider are required")

                    clean_settings, url = validate_service(provider, settings)

                    seen_ids.add(service_id)
                    clean_services.append({
                        "id": service_id,
                        "name": service_name,
                        "provider": provider,
                        "settings": clean_settings,
                        "url": url,
                        "enabled": bool(item.get("enabled", True))
                    })

                with config_lock:
                    config["services"] = clean_services
                    config["apprise_server"] = server
                    config["name"] = str(values.get("name", config["name"]))[:80]
                    config["snapshot_url"] = str(
                        values.get("snapshot_url", config["snapshot_url"])
                    )[:500]
                    config["enable_service"] = bool(
                        values.get("enable_service", config.get("enable_service", True))
                    )
                    event_defaults = {
                        "printer_started": True,
                        "started": True,
                        "paused": True,
                        "resumed": True,
                        "complete": True,
                        "error": True,
                        "cancelled": True
                    }
                    event_values = values.get("events", config.get("events", event_defaults))
                    if not isinstance(event_values, dict):
                        raise ValueError("Invalid notification events")
                    config["events"] = {
                        key: bool(event_values.get(key, default))
                        for key, default in event_defaults.items()
                    }

                    screenshot_values = values.get(
                        "event_screenshots",
                        config.get("event_screenshots", {})
                    )
                    if not isinstance(screenshot_values, dict):
                        raise ValueError("Invalid event screenshot settings")

                    config["event_screenshots"] = {
                        key: (
                            bool(screenshot_values.get(key, False))
                            and config["events"][key]
                        )
                        for key in event_defaults
                    }

                    config["progress_percent"] = max(
                        0, min(100, int(values.get("progress_percent", config["progress_percent"])))
                    )
                    config["progress_screenshot"] = bool(
                        values.get("progress_screenshot", config.get("progress_screenshot", False))
                    )
                    config["poll_interval"] = max(
                        2, min(30, int(values.get("poll_interval", config["poll_interval"])))
                    )
                    config["web_refresh_interval"] = max(
                        2, min(30, int(values.get("web_refresh_interval", config.get("web_refresh_interval", 3))))
                    )
                    selected_language = str(values.get("language", config.get("language", "en")))
                    if not re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?", selected_language):
                        raise ValueError("Invalid language code")
                    if not os.path.isfile(language_file(selected_language + ".json")):
                        raise ValueError("Language pack not found")
                    config["language"] = selected_language
                    save_config()
                screen.edited()             # another name, one service less

                self.send_json({"ok": True})
                return

            if route == "/api/test-event":
                values = self.read_json()
                event_key = str(values.get("event_key", "")).strip().lower()

                templates = {
                    "printer_started": (
                        "printer_started",
                        {"ip": local_ip_address()}
                    ),
                    "started": (
                        "print_started",
                        {"filename": "OpenCreator test print.gcode"}
                    ),
                    "paused": (
                        "print_paused",
                        {"filename": "OpenCreator test print.gcode"}
                    ),
                    "resumed": (
                        "print_resumed",
                        {"filename": "OpenCreator test print.gcode"}
                    ),
                    "complete": (
                        "print_completed",
                        {"filename": "OpenCreator test print.gcode"}
                    ),
                    "error": (
                        "print_error",
                        {
                            "filename": "OpenCreator test print.gcode",
                            "error": "Test error"
                        }
                    ),
                    "cancelled": (
                        "print_cancelled",
                        {"filename": "OpenCreator test print.gcode"}
                    )
                }

                if event_key not in templates:
                    raise ValueError("Unsupported notification event")

                cfg = get_config()
                if not cfg.get("events", {}).get(event_key, True):
                    raise ValueError("Notification event is disabled")

                if not cfg.get("enable_service", True):
                    raise ValueError("Service disabled")

                template_key, template_values = templates[event_key]
                message = notification_text(template_key, **template_values)
                photo = bool(
                    cfg.get("event_screenshots", {}).get(event_key, False)
                )

                threading.Thread(
                    target=send_notification,
                    args=(message, photo),
                    daemon=True
                ).start()

                return self.send_json({"ok": True, "message": "Test queued"})

            if route == "/api/test":
                if not get_config().get("enable_service", True):
                    return self.send_json({"ok": False, "error": "Service disabled"})
                values = self.read_json()
                service_id = str(values.get("service_id", "")).strip()
                service_ids = [service_id] if service_id else None
                if service_id and not any(
                    item.get("id") == service_id
                    for item in get_config().get("services", [])
                ):
                    raise ValueError("Unknown service")
                threading.Thread(
                    target=send_notification,
                    args=(notification_text("test_message"), False, service_ids),
                    daemon=True
                ).start()
                self.send_json({"ok": True, "message": "Test queued"})
                return

            self.send_error(404)

        except ValueError as exc:
            self.send_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            logger.exception("Web request failed")
            self.send_json({"ok": False, "error": str(exc)}, 400)

    def plugin_event(self):
        if not plugins.trusted(self.client_address[0]):
            logger.warning("Plugin notification refused, client not trusted by Moonraker: %s", self.client_address[0])
            return self.send_json({"error": "Client not in Moonraker trusted_clients"}, 403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= PLUGIN_BODY_MAX:
                raise ValueError("Invalid plugin event size")
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            local = ipaddress.ip_address(self.client_address[0]).is_loopback
            return self.send_json(plugins.handle(data, local, why_not_sending(get_config())))
        except Refused as exc:
            return self.send_json({"error": str(exc)}, exc.status)
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, 400)

    def do_DELETE(self):
        route = urllib.parse.urlsplit(self.path).path

        if not self.check_origin():
            return self.send_json({"error": "Invalid request origin"}, 403)
        if not self.require_auth():
            return

        if route.startswith("/api/plugins/"):
            if not plugins.set(route[len("/api/plugins/"):], None):
                return self.send_json({"error": "Unknown plugin"}, 404)
            return self.send_json(plugins.view())

        prefix = "/api/macros/custom/"
        if not route.startswith(prefix):
            self.send_error(404)
            return

        name = urllib.parse.unquote(route[len(prefix):])
        if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", name):
            return self.send_json({"error": "Invalid macro name"}, 400)

        try:
            deleted = delete_custom_macro(CONFIG_DIR, name)
            copied = sync_macros()
            if deleted is False:
                return self.send_json({"error": "Custom macro not found"}, 404)
            self.send_json({"ok": True, "macros": read_custom_macros(CONFIG_DIR), "sbc": copied})
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception:
            logger.exception("Custom macro deletion failed")
            self.send_json({"error": "Custom macro deletion failed"}, 500)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    if "--remove-page" in sys.argv[1:]:
        try:
            print(ask_printer(printer_address(), API_PORT, "cmd/oc-happyscreen", json.dumps({"remove": PAGE}).encode()).get("stdout", "").strip())
        except (OSError, ValueError):
            pass                    # no page there, or the printer is off
        return
    load_config()
    relay_token()
    printer.start()
    screen.start()
    threading.Thread(target=macro_loop, daemon=True, name="macro-sync").start()
    threading.Thread(target=monitor, daemon=True, name="moonraker-monitor").start()
    server = Server((WEB_HOST, WEB_PORT), Handler)
    logger.info("OpenCreator Notifier started; Moonraker: %s; Web: %s:%d",
                MOONRAKER, WEB_HOST, WEB_PORT)
    print("OpenCreator Notifier listening on port %d" % WEB_PORT, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
