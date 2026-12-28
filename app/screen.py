"""What the page of OC Notifier on the printer's touchscreen shows and does. Names of services only: no address, no token."""
from happypage import HappyPage

PAGE = "opencreator_notifier"
EVENTS = {"printer_started": "Printer started", "started": "Print started", "paused": "Print paused", "resumed": "Print resumed",
          "complete": "Print completed", "error": "Print error", "cancelled": "Print cancelled"}
PARTS = {
    "service": ("switch", "Notifications", {}),
    "test": ("button", "Send a test", {}),
    "photo": ("button", "Send a picture of now", {}),
    "plugins": ("switch", "From the other plugins", {}),
}


class Screen(HappyPage):
    """config(): the settings. change(fn): changes and saves them. send(message, photo) -> [{"name", "success", "message"}].
    status(): the state of the printer. test(): the text of the test message."""

    def __init__(self, config, change, send, status, test, version, path, printer, moonraker, log, stop, port):
        self.config, self.change, self.send_now, self.status, self.test_text = config, change, send, status, test
        super().__init__(PAGE, "oc-notifier-screen", "oc_notifier", version, path, printer, moonraker, log, stop, port)

    def parts(self):
        c = self.config()
        parts = dict(PARTS)
        for s in c.get("services", []):
            parts["to:" + str(s.get("id"))] = ("switch", "To " + str(s.get("name"))[:50], {})
        for key, text in EVENTS.items():
            parts["event:" + key] = ("switch", text, {})
        return parts

    def first(self):
        return ["service", "test", "photo"]

    def values(self):
        c = self.config()
        out = {"service": bool(c.get("enable_service", True)), "plugins": bool(c.get("enable_plugins", True))}
        out.update(("to:" + str(s.get("id")), bool(s.get("enabled", True))) for s in c.get("services", []))
        out.update(("event:" + key, bool(c.get("events", {}).get(key, True))) for key in EVENTS)
        return out

    def hidden(self):
        return [] if self.config().get("enable_service", True) else ["test", "photo"]

    def line(self):
        c, s = self.config(), self.status()
        services = c.get("services", [])
        if not c.get("enable_service", True):
            return "Notifications are off", "warning"
        if not services:
            return "No service yet: add one in the page of Notifier, in a browser", "warning"
        if not any(x.get("enabled", True) for x in services):
            return "All the services are off", "warning"
        last = str(s.get("last_event") or "None")
        return "On" if last == "None" else "On. Last: " + last, "success"

    def tap(self, ident, value):
        kind, _, name = ident.partition(":")
        if ident in ("test", "photo"):
            self.later("Sending...", lambda: self.send_it(ident == "photo"))
            return

        def change(config):
            if ident == "service":
                config["enable_service"] = value
            elif ident == "plugins":
                config["enable_plugins"] = value
            elif kind == "event":
                config["events"][name] = value
            else:
                for service in config["services"]:
                    if str(service.get("id")) == name:
                        service["enabled"] = value
            return True
        self.change(change)

    def send_it(self, photo):
        results = self.send_now(self.test_text(), photo)
        wrong = [r for r in results if not r["success"]]
        if not results:
            return "Not sent: no service is on", "danger"
        if wrong:
            return "Not sent to %s: %s" % (", ".join(r["name"] for r in wrong), wrong[0]["message"]), "danger"
        return "Sent to " + ", ".join(r["name"] for r in results), "success"
