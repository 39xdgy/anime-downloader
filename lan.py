"""Letting other devices on the same network in, each after typing a code shown on this Mac.

They get their own listener. The one on 127.0.0.1 never changes, so what comes in through
here can always be told apart from this Mac itself.
"""

import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer

CODE_MINUTES = 15
TRIES = 5  # wrong codes before a new one must be asked for on this Mac
COOKIE = "device"
COOKIE_DAYS = 365


class LanServer(ThreadingHTTPServer):
    outside = True

    def verify_request(self, request, client_address):
        return ipaddress.ip_address(client_address[0]).is_private


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def own_host(host, port):
    """Whether a Host header names this Mac: an address on a home network, or its .local name.

    Refusing other names keeps websites from reaching us under a domain of their own.
    """
    name, _, given = (host or "").rpartition(":")
    if given != str(port):
        return False
    try:
        return ipaddress.IPv4Address(name).is_private
    except ValueError:
        return name.lower().endswith(".local")


def addresses(port):
    """Where other devices find this Mac. The number may change; the name mostly does not."""
    found = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # sends nothing, only picks the network in use
            found.append(s.getsockname()[0])
        except OSError:
            pass  # not on any network
    try:
        name = subprocess.run(
            ["/usr/sbin/scutil", "--get", "LocalHostName"], capture_output=True, text=True
        ).stdout.strip()
    except OSError:
        name = ""
    if name:
        found.append(f"{name}.local")
    return [f"http://{a}:{port}" for a in found]


class Lan:
    def __init__(self, path):
        self.path = path
        self.on, self._devices = False, []  # each {"id", "name", "token": its hash}
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.on, self._devices = saved["on"] is True, list(saved["devices"])
        except (OSError, TypeError, ValueError, KeyError):
            pass
        self._lock = threading.Lock()
        self._handler = self._port = self._server = None
        self._code, self._made, self._wrong = None, 0, 0

    def _save(self):
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps({"on": self.on, "devices": self._devices}, ensure_ascii=False))
        temp.chmod(0o600)
        temp.replace(self.path)

    def attach(self, handler, port):
        """What to serve; starts right away if it was on last time."""
        self._handler, self._port = handler, port
        if self.on:
            try:
                self._open()
            except OSError:
                self.on = False

    def _open(self):
        if not self._server:
            self._server = LanServer(("0.0.0.0", self._port), self._handler)
            threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def turn(self, on):
        with self._lock:
            if on:
                self._open()
            elif self._server:
                self._server.shutdown()
                self._server.server_close()
                self._server = None
            self.on, self._code, self._wrong = on, None, 0
            self._save()

    def new_code(self):
        with self._lock:
            self._code, self._wrong = None, 0

    def forget(self, device_id):
        with self._lock:
            self._devices = [x for x in self._devices if x["id"] != device_id]
            self._save()

    def reply(self):
        """For the settings page on this Mac. A code only exists once someone looks at it here."""
        with self._lock:
            locked = self._wrong >= TRIES
            if not self.on or locked:
                self._code = None
            elif not self._code or time.monotonic() - self._made > (CODE_MINUTES - 2) * 60:
                self._code, self._made = f"{secrets.randbelow(10**6):06}", time.monotonic()
            devices = [{"id": x["id"], "name": x["name"]} for x in self._devices]
            code = self._code
        where = addresses(self._port) if self.on else []
        return {"on": self.on, "addresses": where, "code": code, "locked": locked, "devices": devices}

    def pair(self, code, name):
        """A token for a device that typed the right code, or None. Each code works once."""
        with self._lock:
            fresh = self._code and time.monotonic() - self._made < CODE_MINUTES * 60
            if not self.on or not fresh or self._wrong >= TRIES:
                return None
            if not hmac.compare_digest(self._code.encode(), code.encode()):
                self._wrong += 1
                return None
            self._code, self._wrong = None, 0
            token = secrets.token_urlsafe(32)
            name = " ".join(name.split())[:40] or "新设备"
            self._devices.append({"id": secrets.token_hex(4), "name": name, "token": digest(token)})
            self._save()
            return token

    def knows(self, token):
        mine = digest(token or "")
        return any([hmac.compare_digest(mine, x["token"]) for x in self._devices])
