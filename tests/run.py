#!/usr/bin/env python3
"""Runs the service in a temporary folder against a fake Moonraker, camera and Apprise server.   python3 tests/run.py"""
import base64
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, os.path.join(ROOT, "server"))
from oc_apprise_server import parse_form  # noqa: E402
from sbc_local import strip  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 5000
got, scripts, state = [], [], {"print": "standby"}
printer = {"mode": "tunneled", "print": "standby", "klippy": "ready", "notifier": False, "module": True,
           "file": b"[gcode_macro OLD]\ngcode:\n  M117 old\n"}
failed = 0


def check(name, ok, detail=""):
    global failed
    failed += not ok
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "   %s" % (detail,)))


class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, body, status=200, ctype="application/json"):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if "snapshot" in self.path:
            self.answer(JPEG, ctype="image/jpeg")
        elif self.path == "/server/info":
            self.answer({"result": {"klippy_state": "ready", "klippy_connected": True}})
        elif self.path == "/server/config":
            self.answer({"result": {"config": {"authorization": {"trusted_clients": ["10.0.0.0/8"]}}}})
        else:
            self.answer({"result": {"status": {"print_stats": {"state": state["print"], "filename": "a.gcode"}}}})

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/printer/gcode/script":
            scripts.append(json.loads(data)["script"])
            return self.answer({}, 400 if "BAD" in scripts[-1] else 200)
        fields, image = parse_form(self.headers["Content-Type"], data)
        got.append((fields["urls"], fields["title"], fields["body"], image))
        self.answer({"error": "refused"}, 424 if "broken" in fields["urls"] else 200)


def wait(test, seconds=15):
    end = time.time() + seconds
    while time.time() < end and not test():
        time.sleep(0.1)
    return test()


class FakePrinter(Fake):
    """API Server, Moonraker and notifier of the printer, on one port."""

    def do_GET(self):
        if self.path == "/api/status":
            self.answer({"mode": printer["mode"], "screen": "happy"})
        elif self.path == "/api/cmd":
            self.answer({"commands": ["oc-notifier-macros"] if printer.get("bridge") else ["ocpm-lines"]})
        elif self.path == "/api/host":
            self.answer({"app": "opencreator_notifier", "host": "printer"}, 200 if printer["notifier"] else 404)
        elif self.path == "/server/files/config/notifier/notifier.cfg":
            self.answer(printer["file"] or b"", 200 if printer["file"] else 404, "text/plain")
        elif self.path == "/printer/objects/list":
            self.answer({"result": {"objects": ["webhooks"] + ["oc_sbc_notifier"] * printer["module"]}})
        elif self.path == "/printer/objects/query?configfile=config":
            self.answer({"result": {"status": {"configfile": {"config": {"gcode_macro ON_PRINTER": {}, "gcode_macro old": {}, "mcu": {}}}}}})
        elif self.path == "/server/info":
            self.answer({"result": {"klippy_state": printer["klippy"], "klippy_connected": True}})
        else:
            self.answer({"result": {"status": {"print_stats": {"state": printer["print"], "filename": "soc.gcode"}}}})


    def do_POST(self):
        if self.path == "/api/cmd/oc-notifier-macros":      # the bridge, tunneled mode
            asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "get" in asked:
                out = {"z": printer["file"] and base64.b64encode(zlib.compress(printer["file"])).decode()}
            else:
                printer["file"], out = zlib.decompress(base64.b64decode(asked["z"])), {"changed": True}
                printer["puts"] = printer.get("puts", 0) + 1
            return self.answer({"success": True, "rc": 0, "stdout": json.dumps(out) + "\n", "stderr": ""})
        fields, printer["file"] = parse_form(self.headers["Content-Type"], self.rfile.read(int(self.headers["Content-Length"])))
        printer["target"] = fields
        self.answer({})


creator = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakePrinter)
threading.Thread(target=creator.serve_forever, daemon=True).start()
fake = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=fake.serve_forever, daemon=True).start()
FAKE = "http://127.0.0.1:%d" % fake.server_port
home = tempfile.mkdtemp(prefix="oc-notifier-test-")
data, config, log = (os.path.join(home, x) for x in ("data", "config", "log"))
os.makedirs(data)
os.makedirs(config)
with open(os.path.join(config, "printer.cfg"), "w") as f:
    f.write("[include my.cfg]\n[include missing.cfg]\n")
with open(os.path.join(config, "my.cfg"), "w") as f:
    f.write("[gcode_macro HELLO]\ngcode:\n  M117 hi\n")
with open(os.path.join(data, "config.json"), "w") as f:
    json.dump({"services": [{"id": "a", "name": "Good", "provider": "ntfy", "url": "ntfy://good", "enabled": True,
                             "settings": {"server_url": "https://ntfy.sh", "topic": "x"}}],
               "apprise_server": FAKE, "snapshot_url": FAKE + "/?action=snapshot", "poll_interval": 2,
               "events": {"complete": False}, "event_screenshots": {"started": True, "paused": False, "printer_started": True}}, f)
probe = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
PORT = probe.server_port
probe.server_close()
env = dict(os.environ, HOME=home, OC_DATA_DIR=data, OC_CONFIG_DIR=config, OC_LOG_FILE=log, OC_MOONRAKER_URL=FAKE,
           OC_WEB_PORT=str(PORT), OC_PY_SENDER=os.path.join(home, "none"), OC_PRINTER_HOST="127.0.0.1",
           **{"OC_PRINTER_%s_PORT" % n: str(creator.server_port) for n in ("API", "MOONRAKER", "NOTIFIER")}, PYTHONDONTWRITEBYTECODE="1")
service = subprocess.Popen([sys.executable, os.path.join(ROOT, "app", "notifier.py")], env=env, stdout=subprocess.DEVNULL)


def call(path, body=None, method=None, **headers):
    raw = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), data=raw, method=method,
                                     headers=dict({"Content-Type": "application/json"}, **headers))
    try:
        with urllib.request.urlopen(request, timeout=20) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read()
        return exc.code, json.loads(text) if text[:1] == b"{" else text


try:
    def up():
        try:
            return call("/api/host")[0] == 200
        except OSError:
            return False
    check("starts", wait(up))
    check("says it is the SBC", call("/api/host")[1] == {"app": "opencreator_notifier", "host": "sbc"})
    check("settings need a login", call("/api/config")[0] == 401 and call("/api/test", {})[0] == 401)
    check("wrong login refused", call("/api/login", {"username": "nobody", "password": "x"})[0] == 401)
    check("files are private", all(os.stat(os.path.join(data, n)).st_mode & 0o77 == 0
                                   for n in ("config.json", "moonraker.secrets")))

    state["print"] = "printing"
    check("print started, with photo", wait(lambda: got) and got[0][1:] ==
          ("Creator 5", "[Tunneled] Print started: a.gcode", JPEG), got)
    state["print"] = "paused"
    check("paused, without photo", wait(lambda: len(got) > 1) and got[1][2:] == ("[Tunneled] Print paused: a.gcode", None), got)
    state["print"] = "complete"
    time.sleep(5)
    check("disabled event not sent", len(got) == 2, got)

    del got[:]
    printer.update(mode="soc", klippy="startup")
    time.sleep(9)
    check("SoC: nothing until Klipper of the printer is ready", got == [], got)
    printer["klippy"] = "ready"
    check("SoC: Klipper started, with photo", wait(lambda: got) and got[0][2].startswith("[SOC] ") and "127.0.0.1" in got[0][2]
          and got[0][3] == JPEG, got)
    printer["print"] = "printing"
    check("SoC: print started, with photo", wait(lambda: len(got) > 1) and got[1][2:] == ("[SOC] Print started: soc.gcode", JPEG), got)
    printer["mode"] = None
    time.sleep(6)
    printer["print"] = "paused"
    check("SoC: API Server silent, the mode stays", wait(lambda: len(got) > 2) and got[2][2] == "[SOC] Print paused: soc.gcode", got)
    printer.update(mode="tunneled", print="standby")
    check("back in tunneled mode", wait(lambda: len(got) > 3) and got[3][2].startswith("[Tunneled] "), got)
    printer.update(mode="soc", notifier=True)
    time.sleep(8)
    printer["print"] = "printing"
    time.sleep(5)
    check("SoC: quiet if the printer has its own notifier", len(got) == 4, got)
    printer.update(mode="tunneled", notifier=False, print="standby")
    wait(lambda: len(got) > 4)
    del got[:]
    code, reply = call("/api/plugin-event", {"source": "p1", "message": "Hi", "title": "T", "photo": True, "macro": "PAUSE"})
    check("plugin event accepted", code == 200 and reply == {"ok": True, "accepted": True, "image": True}, reply)
    check("plugin event sent", wait(lambda: got) and got[0][1:] == ("Creator 5 - T", "[Tunneled] Hi", JPEG), got)
    check("macro passed to Moonraker", wait(lambda: scripts) and scripts == ["PAUSE"], scripts)
    code, reply = call("/api/plugin-event", {"source": "p1", "message": "b", "image_base64": base64.b64encode(b"no").decode()})
    check("bad image does not stop the message", reply.get("accepted") and reply["image"] is False and "JPEG" in reply["image_error"], reply)
    code, reply = call("/api/plugin-event", {"source": "p1", "message": "b", "image": "/etc/passwd"})
    check("image outside the allowed folders refused", "printer_data" in reply.get("image_error", ""), reply)
    check("invalid events", [call("/api/plugin-event", b)[0] for b in ({}, {"source": "a b", "message": "x"}, {"source": "a"}, [])] == [400] * 4)
    codes = [call("/api/plugin-event", {"source": "p1", "message": "x"})[0] for _ in range(4)]
    check("rate limit", codes == [200, 200, 200, 429], codes)

    with open(os.path.join(data, "moonraker.secrets")) as f:
        token = json.load(f)["opencreator_notifier"]["_relay_token"]
    auth = {"Authorization": "Basic " + base64.b64encode((token + ":").encode()).decode()}
    check("macro relay needs the token", call("/api/macro-event", {"name": "HELLO"})[0] == 401
          and call("/api/macro-event", {"name": "HELLO"}, **auth) == (200, {"ok": True}))

    PASSWORD = os.environ.get("TEST_PASSWORD")
    if PASSWORD:
        import getpass
        request = urllib.request.Request("http://127.0.0.1:%d/api/login" % PORT, method="POST",
                                         data=json.dumps({"username": getpass.getuser(), "password": PASSWORD}).encode())
        with urllib.request.urlopen(request) as r:
            cookie = {"Cookie": r.headers["Set-Cookie"].split(";")[0]}
        settings = call("/api/config", **cookie)[1]
        check("config", settings["apprise_server"] == FAKE and settings["apprise_local"] is False)
        check("page data", call("/api/status", **cookie)[1]["host"] == "sbc" and len(call("/api/providers", **cookie)[1]["providers"]) == 15
              and call("/api/plugins", **cookie)[1]["plugins"][0]["count"] == 6 and len(call("/api/languages", **cookie)[1]["languages"]) == 3)
        pack = {"code": "de", "name": "German", "native_name": "Deutsch", "version": 2, "interface": {"title": "x" * 40000, "other": "y"},
                "notifications": {"print_started": "Los: {filename}"}}
        check("language uploaded, with texts missing", call("/api/languages", pack, **cookie)[0] == 200
              and os.path.isfile(os.path.join(data, "languages", "de.json")) and call("/api/languages/de.json", **cookie)[1]["code"] == "de"
              and [x["code"] for x in call("/api/languages", **cookie)[1]["languages"]] == ["de", "en", "fr", "it"])
        check("wrong languages refused", all(call("/api/languages", dict(pack, **bad), **cookie)[0] == 400 for bad in (
            {"interface": {"zz": "x"}}, {"notifications": {"print_started": "Los"}}, {"code": "../x"}, {"version": 1})))
        check("language chosen", call("/api/config", {"language": "de"}, **cookie)[0] == 200
              and call("/api/config", {"language": "es"}, **cookie)[0] == 400 and call("/api/config", {"language": "en"}, **cookie)[0] == 200)
        found = call("/api/macros/existing", **cookie)[1]["macros"]
        check("macros found", [m["name"] for m in found["macros"]] == ["HELLO"] and len(found["warnings"]) == 1, found)
        check("OLD taken from the printer at the first copy", [m["name"] for m in call("/api/macros/custom", **cookie)[1]["macros"]] == ["OLD"])
        mine = {"macros": [{"name": "MINE", "content": "[gcode_macro MINE]\ngcode:\n  M117 x"}]}
        check("custom macro written and removed", call("/api/macros/custom", mine, **cookie)[0] == 200
              and call("/api/macros/custom", **cookie)[1]["editable"] is True
              and [m["name"] for m in call("/api/macros/custom/MINE", method="DELETE", **cookie)[1]["macros"]] == [])
        # ---- the same macros on the printer, in SoC mode
        call("/api/macros/preferences", {"name": "on_printer", "preferences": {"enabled": True, "notify": True}}, **cookie)
        both = {"macros": [{"name": "OLD", "content": "[gcode_macro OLD]\ngcode:\n  M117 old"}] + mine["macros"]}
        check("tunneled: copied later", call("/api/macros/custom", both, **cookie)[1]["sbc"]["status"] == "later" and b"MINE" not in printer["file"])
        printer.update(mode="soc")
        check("SoC: known", wait(lambda: call("/api/status", **cookie)[1]["mode"] == "SOC"))
        check("SoC: copied", call("/api/macros/sync", {}, **cookie)[1]["sbc"] == {"status": "synced", "changed": True} and b"MINE" in printer["file"]
              and printer["target"] == {"root": "config", "path": "notifier"}, printer)
        check("SoC: nothing to copy again", call("/api/macros/sync", {}, **cookie)[1]["sbc"] == {"status": "synced", "changed": False})
        check("SoC: the macros of the printer are listed", [m["name"] for m in call("/api/macros/existing", **cookie)[1]["macros"]["macros"]] == ["ON_PRINTER"])
        printer["module"] = False
        check("SoC: module missing on the printer", call("/api/macros/sync", {}, **cookie)[1]["sbc"]["status"] == "no_integration")
        check("SoC: deleted there too", call("/api/macros/custom/MINE", method="DELETE", **cookie)[1]["sbc"]["changed"] and b"MINE" not in printer["file"])
        check("the preference of a macro of the printer stays", call("/api/macro-watch")[1]["macros"] == ["ON_PRINTER"])
        printer.update(mode="tunneled")
        check("tunneled again", wait(lambda: call("/api/status", **cookie)[1]["mode"] == "TUNNELED"))
        time.sleep(4)
        printer["bridge"] = True
        there = call("/api/macros/custom", both, **cookie)[1]["sbc"]
        check("tunneled, API Server with the command: copied at once", there == {"status": "synced", "changed": True} and b"MINE" in printer["file"], there)
        time.sleep(8)
        check("tunneled: once is enough", printer["puts"] == 1, printer["puts"])
        call("/api/macros/custom/MINE", method="DELETE", **cookie)
        check("tunneled: deleted there too", b"MINE" not in printer["file"])
        del got[:]
        call("/api/macros/preferences", {"name": "hello", "preferences": {"enabled": True, "notify": True, "screenshot": True}}, **cookie)
        call("/api/macro-event", {"name": "HELLO"}, **auth)
        check("macro notification", wait(lambda: got) and got[0][2:] == ("[Tunneled] Macro executed: HELLO", JPEG), got)
        for text, ok in (("https://x", False), ("a b", False), ("1.2.3.4:99999", False), ("", False), (FAKE[7:] + "/notify/", True)):
            check("Apprise server %r" % text, (call("/api/config", {"apprise_server": text}, **cookie)[0] == 200) == ok)
        check("server address completed", call("/api/config", **cookie)[1]["apprise_server"] == FAKE)
        code, reply = call("/api/provider/ntfy/config", {"name": "N", "settings": {"server_url": "https://ntfy.sh", "topic": "t"}}, **cookie)
        check("service added", code == 200 and len(call("/api/config", **cookie)[1]["services"]) == 2, reply)
        del got[:]
        check("test event", call("/api/test-event", {"event_key": "started"}, **cookie)[0] == 200 and wait(lambda: len(got) == 2)
              and got[0][3] == JPEG, got)
        call("/api/plugins", {"id": "p1", "enabled": False}, **cookie)
        check("plugin switched off", call("/api/plugin-event", {"source": "p1", "message": "x"})[1].get("reason") == "disabled")
        check("plugin forgotten", call("/api/plugins/p1", method="DELETE", **cookie)[1]["plugins"] == [])
        check("another site refused", call("/api/test", {}, Origin="http://evil", **cookie)[0] == 403)
        call("/api/config", {"enable_service": False}, **cookie)
        check("service off", call("/api/test", {}, **cookie)[1]["ok"] is False and
              call("/api/plugin-event", {"source": "p2", "message": "x"})[1].get("reason") == "service_off")
        call("/api/logout", {}, **cookie)
        check("logout", call("/api/config", **cookie)[0] == 401)
    else:
        print("SKIP the page API: TEST_PASSWORD=<password of this user> to test it")
    with open(log) as f:
        text = f.read()
    check("no errors in the log, no token either", "Traceback" not in text and token not in text, text[-1500:])
finally:
    service.terminate()

old = ("# mine\n[gcode_macro X]\ngcode:\n  M117 x\n\n# OpenCreator Notifier - Tunneled integration\n[oc_notifier]\nremote_mode: True\n\n"
       "# Custom macros copied from the Creator 5 (SoC mode); optional include.\n[include notifier/notifier.cf[g]]\n# BEGIN oc-wled\n[include wled.cfg]\n")
check("old part of my-printer.cfg removed, the rest kept", strip(old) ==
      "# mine\n[gcode_macro X]\ngcode:\n  M117 x\n\n# BEGIN oc-wled\n[include wled.cfg]\n", strip(old))
print("ALL OK" if not failed else "%d FAILED" % failed)
sys.exit(bool(failed))
