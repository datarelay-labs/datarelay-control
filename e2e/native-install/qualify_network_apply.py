"""Installed network-settings apply round trip on a disposable hosted VM.

The admin API saves new listener ports and applies them; the root nginx
apply helper (path-activated) must move the nginx listeners, record them in
its helper-owned active state and leave every installer receipt, the env file
and the conf.d stub byte-identical. The listeners are then moved back.
"""
import json
import secrets
import socket
import subprocess
import time
from pathlib import Path

from qualify_initial import require, root_binding, file_hash

ACTIVE = Path("/etc/datarelay-control/nginx-apply/site/active.json")
STUB = Path("/etc/nginx/conf.d/datarelay-control.conf")
CERT = Path("/opt/datarelay-control/.install-tls.crt")
BASE = (18080, 18443)
# 18081 is taken by the hosted alongside nginx fixture site.
MOVED = (18082, 18444)


def listening(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(2)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def listener_report(ports):
    # Diagnostics only: listening sockets for the ports and the listen lines.
    rows = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True, timeout=10).stdout.splitlines()
    rows = [row for row in rows if any(f":{p} " in row for p in ports)]
    site = Path("/etc/datarelay-control/nginx-apply/site/site.conf").read_text().splitlines()
    listen = [line.strip() for line in site if line.strip().startswith("listen")]
    conf = sorted(str(p) for p in Path("/etc/nginx").rglob("*") if p.is_file() and any(
        str(port) in p.read_text(errors="ignore") for port in ports))
    return json.dumps({"sockets": rows, "listen": listen, "files": conf})


def released(port, seconds=20):
    # nginx closes listeners that left the configuration once the reload
    # (asynchronous to systemctl reload) has replaced the worker set.
    deadline = time.monotonic() + seconds
    while listening(port):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.5)
    return True


class Api:
    def __init__(self, nginx, port):
        self.nginx, self.port, self.token = nginx, port, None

    def call(self, method, path, body=None):
        _, connect = self.nginx.local_https_connection(port=self.port, server_name="_", cert=CERT)
        connection = connect()
        try:
            headers = {"Content-Type": "application/json"}
            if self.token:
                headers["Authorization"] = "Bearer " + self.token
            connection.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
            result = connection.getresponse()
            data = result.read(1048577)
        finally:
            connection.close()
        # Never print response bodies: they can carry tokens.
        require(result.status == 200 and len(data) <= 1048576, f"{method} {path} -> {result.status}")
        return json.loads(data) if data else None


def login(api, password):
    api.token = None
    api.token = api.call("POST", "/api/v1/auth/login", {"username": "admin", "password": password})["access_token"]


def move(api, ports):
    api.call("PUT", "/api/v1/admin/network-settings", {"http_port": ports[0], "https_port": ports[1]})
    result = api.call("POST", "/api/v1/admin/network-settings/apply")
    require(result["success"] is True and result["status"] == "applied", "network apply was not applied")
    state = json.loads(ACTIVE.read_text())
    require((state["http_port"], state["https_port"]) == ports and state["tls_active"] is True
            and state["request_id"] == result["request_id"], "helper active state differs")
    require(listening(ports[0]) and listening(ports[1]), "nginx is not listening on the applied ports")
    return result["request_id"]


def qualify_network_apply(nginx, record):
    require(json.loads(ACTIVE.read_text())["https_port"] == BASE[1], "unexpected initial listener state")
    before, stub = root_binding(), file_hash(STUB)
    api = Api(nginx, BASE[1])
    login(api, "admin")
    password = "Qual-" + secrets.token_urlsafe(24)
    api.call("POST", "/api/v1/auth/change-password",
             {"current_password": "admin", "new_password": password, "confirm_new_password": password})
    login(api, password)
    current = api.call("GET", "/api/v1/admin/network-settings")
    require((current["http_port"], current["https_port"]) == BASE, "network settings do not match the install")
    first = move(api, MOVED)
    require(released(BASE[1]), "previous HTTPS listener was not released: " + listener_report((*BASE, *MOVED)))
    require(nginx.verify_https(port=MOVED[1], server_name="_", cert=CERT, password=None),
            "HTTPS health failed on the moved port")
    api.port = MOVED[1]
    login(api, password)
    second = move(api, BASE)
    require(released(MOVED[1]), "moved HTTPS listener was not released: " + listener_report((*BASE, *MOVED)))
    require(nginx.verify_https(port=BASE[1], server_name="_", cert=CERT, password=None),
            "HTTPS health failed after moving back")
    require(root_binding() == before and file_hash(STUB) == stub,
            "network apply changed installer receipts, env file or the conf.d stub")
    record("native-network-apply-round-trip", moved=list(MOVED), restored=list(BASE),
           requests=[first, second], receipts_unchanged=True)
