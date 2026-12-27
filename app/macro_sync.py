"""The custom macros (notifier/notifier.cfg) are written here and copied to the printer, through its Moonraker. That one
runs in SoC mode only: a change made in tunneled mode is copied at the next switch. The Klipper module that reports the
macros of the printer comes with its API Server (1.24.0 or later)."""
import json
import logging
import os
import urllib.error
import urllib.request
import uuid

from macro_manager import read_custom_macros, save_custom_macros

logger = logging.getLogger("opencreator.notifier")
FILE = "notifier/notifier.cfg"
MODULE = "oc_sbc_notifier"
TIMEOUT = 5


def _json(url):
    with urllib.request.urlopen(url, timeout=TIMEOUT) as r:
        return json.load(r)["result"]


def _upload(moonraker, data):
    boundary = uuid.uuid4().hex
    head = "".join('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, k, v)
                   for k, v in (("root", "config"), ("path", os.path.dirname(FILE))))
    head += ('--%s\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\nContent-Type: application/octet-stream\r\n\r\n'
             % (boundary, os.path.basename(FILE)))
    request = urllib.request.Request(moonraker + "/server/files/upload", method="POST",
                                     data=head.encode() + data + ("\r\n--%s--\r\n" % boundary).encode(),
                                     headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    with urllib.request.urlopen(request, timeout=TIMEOUT):
        pass


def _adopt(config_dir, theirs):
    """First copy: the macros that only the printer has are taken here, not lost."""
    folder = os.path.join(config_dir, ".oc-notifier-printer")
    os.makedirs(os.path.join(folder, "notifier"), exist_ok=True)
    path = os.path.join(folder, FILE)
    try:
        with open(path, "wb") as f:
            f.write(theirs)
        mine = read_custom_macros(config_dir)
        names = {m["name"].casefold() for m in mine}
        extra = [m for m in read_custom_macros(folder) if m["name"].casefold() not in names]
        if extra:
            save_custom_macros(config_dir, mine + extra)
            logger.info("Custom macros taken from the printer: %s", ", ".join(m["name"] for m in extra))
    finally:
        if os.path.exists(path):
            os.unlink(path)
        os.rmdir(os.path.dirname(path))
        os.rmdir(folder)


def push(config_dir, data_dir, moonraker):
    """{"status": synced|no_integration|failed|no_file, "changed": bool}"""
    marker = os.path.join(data_dir, "printer-macros")       # there after the first copy
    source = os.path.join(config_dir, FILE)
    try:
        try:
            with urllib.request.urlopen("%s/server/files/config/%s" % (moonraker, FILE), timeout=TIMEOUT) as r:
                theirs = r.read(4 << 20)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            theirs = None
        if theirs and not os.path.exists(marker):
            _adopt(config_dir, theirs)
        if not os.path.exists(source):
            return {"status": "no_file", "changed": False}
        with open(source, "rb") as f:
            mine = f.read()
        changed = mine != theirs
        if changed:
            _upload(moonraker, mine)
            logger.info("Custom macros copied to the printer")
        open(marker, "w").close()
        there = MODULE in _json(moonraker + "/printer/objects/list")["objects"]
        return {"status": "synced" if there else "no_integration", "changed": changed}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Custom macros not copied to the printer: %s", exc)
        return {"status": "failed", "changed": False}


def printer_macros(moonraker, custom):
    """The macros of the Klipper of the printer, like scan_existing_macros(); custom: names to leave out."""
    settings = _json(moonraker + "/printer/objects/query?configfile=config")["status"]["configfile"]["config"]
    names = sorted((key.split(None, 1)[1] for key in settings if key.lower().startswith("gcode_macro ")), key=str.casefold)
    rows = [{"name": n, "file": "printer", "line": 0, "duplicated": False, "definition_index": 1, "definition_count": 1}
            for n in names if n.casefold() not in custom]
    return {"entry_file": "printer.cfg", "files": ["printer"], "macros": rows, "warnings": [], "file_count": "",
            "macro_definition_count": len(rows), "duplicate_names": []}
