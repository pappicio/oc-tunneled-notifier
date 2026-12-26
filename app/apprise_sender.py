"""Delivers a notification: through Apprise on this SBC (oc_sender.py, a child process that exits when it is done, so
Apprise never stays in memory) or through an Apprise server on another machine (POST /notify/, no Apprise here)."""
import json
import logging
import os
import subprocess
import urllib.error
import urllib.request
import uuid

from net import by_ip

logger = logging.getLogger("opencreator.notifier")
HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "oc_sender.py")
PYTHON = os.environ.get("OC_PY_SENDER") or os.path.expanduser("~/opencreator_notifier_venv/bin/python")


def local_available():
    return os.access(PYTHON, os.X_OK)


def _result(service, ok, message):
    return {"id": service.get("id", ""), "name": service.get("name", "Unnamed"), "success": ok, "message": message}


def _local(services, title, message, attachment):
    def failure(detail):
        return [_result(s, False, detail) for s in services]

    if not local_available():
        return failure("Apprise is not installed on this machine")
    job = {"services": services, "title": title, "message": message, "attachment": attachment}
    try:
        proc = subprocess.run([PYTHON, HELPER], input=json.dumps(job).encode("utf-8"), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=180)
    except (OSError, subprocess.SubprocessError) as exc:
        return failure("Apprise could not run: %s" % type(exc).__name__)
    try:
        results = json.loads(proc.stdout.decode("utf-8"))
        if proc.returncode == 0 and isinstance(results, list):
            return results
    except ValueError:
        pass
    tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
    return failure("Apprise failed (exit %s) %s" % (proc.returncode, " ".join(tail)))


def _form(fields, image):
    boundary = uuid.uuid4().hex
    out = []
    for name, value in fields:
        out.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, name, value)).encode("utf-8"))
    if image:
        kind = "png" if image[:4] == b"\x89PNG" else "jpeg"
        out += [('--%s\r\nContent-Disposition: form-data; name="attach"; filename="snapshot.%s"\r\nContent-Type: image/%s\r\n\r\n'
                 % (boundary, "png" if kind == "png" else "jpg", kind)).encode("utf-8"), image, b"\r\n"]
    out.append(("--%s--\r\n" % boundary).encode("utf-8"))
    return b"".join(out), "multipart/form-data; boundary=" + boundary


def _remote(server, service, title, message, image):
    body, ctype = _form([("urls", service.get("url", "")), ("title", title), ("body", message)], image)
    request = urllib.request.Request(by_ip(server) + "/notify/", data=body, method="POST",
                                     headers={"Content-Type": ctype, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            if response.status == 204:
                return _result(service, False, "Apprise server %s: nothing was sent" % server)
            return _result(service, True, "Notification sent")
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read(65536).decode("utf-8")).get("error") or ""
        except (ValueError, AttributeError, OSError):
            detail = ""
        return _result(service, False, "Apprise server %s: HTTP %d %s" % (server, exc.code, detail))
    except (OSError, ValueError) as exc:
        return _result(service, False, "Apprise server %s: %s" % (server, getattr(exc, "reason", exc)))


def send_to_all(services, title, message, attachment=None, server=""):
    enabled = [s for s in services if s.get("enabled", True)]
    if not enabled:
        return []
    if not server:
        return _local(enabled, title, message, attachment)
    image = None
    if attachment:
        try:
            with open(attachment, "rb") as f:
                image = f.read()
        except OSError:
            logger.warning("Attachment not readable: %s", attachment)
    return [_remote(server, s, title, message, image) for s in enabled]
