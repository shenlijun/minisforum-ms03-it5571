#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-only
"""MS-03 hardware monitor for Debian / PVE. No writable hwmon API or control socket."""
import argparse
import collections
import concurrent.futures
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import smart

SYS = Path("/sys")
RUNTIME = Path("/run/minisforum-monitor")
SNAPSHOT = RUNTIME / "status.json"
PAGE = Path(__file__).with_name("dashboard.html")
INTERVAL = 5
SMART_INTERVAL = 300
EC = {"ms03_it5571"}
CPU = {"coretemp", "cpu_thermal", "acpitz", "i915", "xe"}
SENSOR = re.compile(r"(temp|fan)([0-9]+)_input")


def samples(root=SYS):
    """Read only sensor inputs and their labels."""
    rows = []
    for chip in sorted((root / "class/hwmon").glob("hwmon[0-9]*")):
        name = smart.read(chip / "name")
        if name not in EC | CPU:
            continue
        for entry in sorted(chip.glob("*_input")):
            match = SENSOR.fullmatch(entry.name)
            if not match:
                continue
            kind, index = match.groups()
            if kind == "fan" and name not in EC:
                continue
            channel = kind + index
            label = smart.read(chip / (channel + "_label")) or channel
            try:
                raw = int(smart.read(entry))
                if kind == "temp":
                    value = round(raw / 1000, 1) if -60000 <= raw <= 150000 else None
                else:
                    value = raw if 0 <= raw < 65535 else None
            except ValueError:
                value = None
            rows.append(dict(chip=name, channel=channel, label=label, kind=kind, value=value,
                             id=chip.name + "/" + name + "/" + channel))
    return rows


class Monitor:
    def __init__(self, root=SYS):
        self.root = root
        self.history = {}
        self.smart = dict(smart_at=0, disks=[], smart_error="")
        self.identity = dict(host=socket.gethostname(),
                             product=smart.read(root / "class/dmi/id/product_name"),
                             board=smart.read(root / "class/dmi/id/board_name"))

    def snapshot(self):
        sensors = samples(self.root)
        cache = {}
        for s in sensors:
            points = self.history.get(s["id"], collections.deque(maxlen=600 // INTERVAL))
            points.append(s["value"])
            cache[s["id"]] = points
            s["trend"] = list(points)
        self.history = cache
        ec = [s for s in sensors if s["chip"] in EC]
        warning = ""
        if not ec:
            warning = "未发现 IT5571 hwmon 设备，请检查 ms03_it5571 模块和内核日志。"
        elif not any(s["kind"] == "temp" for s in ec):
            warning = "IT5571 未提供温度通道，请检查 ACPI EC 与 ms03_ec_temps 参数。"
        if any(s["value"] is None for s in sensors):
            warning += " 部分通道暂时不可读。"
        return dict(**self.identity, **self.smart, time=int(time.time()),
                    sensors=sensors, warning=warning.strip())


def serialize(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def publish(data, dest=SNAPSHOT):
    # Only the collector can modify this directory. Never write to /sys or /dev.
    payload = serialize(data)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(payload)
            f.flush()
            os.fchmod(f.fileno(), 0o644)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)


def collector():
    app = Monitor()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = None
        next_smart = 0
        while True:
            start = time.monotonic()
            if future is not None and future.done():
                try:
                    app.smart = future.result()
                except Exception:
                    logging.exception("SMART scan failed")
                    app.smart["smart_error"] = "本轮硬盘采集失败，显示上次结果。"
                future = None
                next_smart = start + SMART_INTERVAL
            if future is None and start >= next_smart:
                future = pool.submit(smart.collect)
            publish(app.snapshot())
            time.sleep(max(0, INTERVAL - (time.monotonic() - start)))


class ReadOnly(BaseHTTPRequestHandler):
    server_version = "MinisforumMonitor/1"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(6)

    def log_request(self, code="-", size="-"):
        pass

    def do_GET(self):
        if self.path == "/":
            body, mime = self.server.page, "text/html"
        elif self.path == "/api/status":
            try:
                body = self.server.snapshot.read_bytes()
            except OSError:
                self.send_error(503, "Waiting for collector")
                return
            mime = "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_GET

    def reject(self):
        self.send_response(405)
        self.send_header("Allow", "GET, HEAD")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = reject


LAN_NETWORKS = tuple(ipaddress.IPv4Network(cidr) for cidr in
                     ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
PORT = 9571


def is_lan(text):
    try:
        ip = ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return any(ip in net for net in LAN_NETWORKS)


def ip_info(*args):
    # Netlink queries only. No outgoing socket probe, DNS or public service.
    raw = subprocess.check_output(["ip", "-j", "-4", *args], timeout=5,
                                  env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
    return json.loads(raw)


def lan_address(requested="auto"):
    """Select one assigned private IPv4. Never bind a public or wildcard socket."""
    assigned = {}
    for link in ip_info("address", "show", "up", "scope", "global"):
        if "LOOPBACK" in link.get("flags", []) or link.get("operstate") == "DOWN":
            continue
        for info in link.get("addr_info", []):
            addr = info.get("local", "")
            if info.get("family") == "inet" and is_lan(addr):
                assigned.setdefault(link["ifname"], set()).add(addr)
    candidates = set().union(*assigned.values())
    if requested != "auto":
        if requested not in candidates:
            raise ValueError("LAN_IP must be a private IPv4 assigned to an active local interface")
        return requested
    routes = [r for r in ip_info("route", "show", "default")
              if r.get("dev") and "linkdown" not in r.get("flags", [])]
    if routes:
        metric = min(r.get("metric", 0) for r in routes)
        candidates = set()
        for route in routes:
            if route.get("metric", 0) != metric:
                continue
            ips = assigned.get(route["dev"], set())
            preferred = route.get("prefsrc")
            candidates.update({preferred} if preferred in ips else ips)
    if len(candidates) != 1:
        raise ValueError("No unique LAN address. Set LAN_IP in /etc/default/minisforum-monitor")
    return candidates.pop()


class LanServer(ThreadingHTTPServer):
    def verify_request(self, request, client_address):
        return is_lan(client_address[0]) or ipaddress.IPv4Address(client_address[0]).is_loopback


def server(port=PORT, snapshot=SNAPSHOT):
    page = PAGE.read_bytes()
    address = lan_address(os.environ.get("LAN_IP", "auto").strip())
    http = LanServer((address, port), ReadOnly)
    http.page, http.snapshot = page, snapshot
    return http


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command", choices=["collect", "serve", "status", "once"])
    args = cli.parse_args()
    if args.command == "collect":
        collector()
    elif args.command == "serve":
        try:
            with server() as http:
                addr, port = http.server_address
                print(f"Dashboard http://{addr}:{port}/", flush=True)
                http.serve_forever()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            cli.exit(1, f"Dashboard unavailable: {exc}\n")
    elif args.command == "status":
        try:
            print(SNAPSHOT.read_text())
        except OSError:
            cli.exit(1, "No snapshot. Check minisforum-monitor-collector.service.\n")
    else:
        app = Monitor()
        app.smart = smart.collect()
        print(serialize(app.snapshot()).decode())


if __name__ == "__main__":
    main()
