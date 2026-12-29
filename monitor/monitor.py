#!/usr/bin/python3
# SPDX-License-Identifier: GPL-2.0-only
"""MS-03 hardware monitor for Debian / PVE. No writable hwmon API or control socket."""
import argparse
import base64
import collections
import concurrent.futures
import gzip
import html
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

import diskio
import smart

SYS = Path("/sys")
RUNTIME = Path("/run/minisforum-monitor")
SNAPSHOT = RUNTIME / "status.json"
PAGE = Path(__file__).with_name("dashboard.html")
INTERVAL = 5
SMART_INTERVAL = 300
FAN_CHIP = "ms03_it5571"
TEMP_CHIPS = {"coretemp", "cpu_thermal", "acpitz", "i915", "xe"}
SENSOR = re.compile(r"(temp|fan)([0-9]+)_input")


def samples(root=SYS):
    """Read only sensor inputs and their labels."""
    rows = []
    for chip in sorted((root / "class/hwmon").glob("hwmon[0-9]*")):
        name = smart.read(chip / "name")
        if name == FAN_CHIP:
            # Never open temperature attributes, including on a legacy module.
            pattern = "fan*_input"
        elif name in TEMP_CHIPS:
            pattern = "temp*_input"
        else:
            continue
        for entry in sorted(chip.glob(pattern)):
            match = SENSOR.fullmatch(entry.name)
            if not match:
                continue
            kind, index = match.groups()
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


def cpu_model(proc):
    """Read the first nonempty x86 model name, once per collector start."""
    for line in smart.read(proc / "cpuinfo").splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "model name" and value.strip():
            return " ".join(value.split())
    return ""


def host_uptime(proc, stat, stamp):
    """Report elapsed host time and the boot date in the server's time zone."""
    # The second /proc/uptime column is aggregate CPU idle time.
    value = re.match(r"^([0-9]{1,12})(?:\.[0-9]+)?(?:\s|$)", smart.read(proc / "uptime"))
    elapsed = int(value[1]) if value else None
    match = re.search(r"^btime[ \t]+([0-9]{1,12})[ \t]*$", stat, re.M)
    boot = int(match[1]) if match and 0 < int(match[1]) <= stamp else None
    if elapsed is None and boot is not None:
        elapsed = stamp - boot
    if boot is None and elapsed is not None and elapsed <= stamp:
        boot = stamp - elapsed
    local = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(boot)) if boot is not None else None
    return elapsed, local


def cpu_sample(stat):
    """Return aggregate counters and the IDs of currently online CPUs."""
    lines = stat.splitlines()
    ids = [int(m[1]) for line in lines if (m := re.match(r"cpu(\d+)\s", line))]
    fields = lines[0].split() if lines else []
    # guest and guest_nice are already counted in user and nice.
    if len(fields) < 9 or fields[0] != "cpu":
        return None, ids
    try:
        ticks = tuple(map(int, fields[1:9]))
    except ValueError:
        return None, ids
    return (ticks if min(ticks) >= 0 else None), ids


def cpu_percent(previous, current):
    if previous is None or current is None:
        return None
    delta = [b - a for a, b in zip(previous, current)]
    # iowait can decrease on Linux. Rebase on other counter resets.
    delta[4] = max(0, delta[4])
    total = sum(delta)
    if min(delta) < 0 or not total:
        return None
    return round(100 * (total - delta[3] - delta[4]) / total, 1)


def frequency_samples(root, proc, ids):
    """Sample each logical CPU once, filling gaps by processor ID."""
    values = {}
    for i in ids:
        base = root / "devices/system/cpu" / f"cpu{i}" / "cpufreq"
        for name in ("cpuinfo_cur_freq", "scaling_cur_freq"):
            try:
                mhz = float(smart.read(base / name)) / 1000
            except ValueError:
                continue
            if 0 < mhz < float("inf"):
                values[i] = mhz
                break
    if not ids or len(values) < len(ids):
        cpu = None
        for line in smart.read(proc / "cpuinfo").splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "processor":
                cpu = int(value) if value.strip().isdecimal() else None
            elif key.strip() == "cpu MHz" and cpu is not None and cpu not in values:
                try:
                    mhz = float(value)
                except ValueError:
                    continue
                if (not ids or cpu in ids) and 0 < mhz < float("inf"):
                    values[cpu] = mhz
    return values


def frequency_summary(values):
    if not values:
        return dict(avg_mhz=None, min_mhz=None, max_mhz=None, count=0)
    speeds = values.values()
    return dict(avg_mhz=round(sum(speeds) / len(speeds), 1),
                min_mhz=round(min(speeds), 1), max_mhz=round(max(speeds), 1),
                count=len(speeds))


def core_frequencies(root, proc, ids, values):
    """Match coretemp's physical Core N, never the logical cpuN or hwmon index."""
    groups = collections.defaultdict(list)
    domains = collections.defaultdict(set)
    fallback = None
    for cpu in ids or values:
        topology = root / "devices/system/cpu" / f"cpu{cpu}" / "topology"
        core = smart.read(topology / "core_id")
        package = smart.read(topology / "physical_package_id")
        die = smart.read(topology / "die_id")
        if not core.isdecimal():
            if fallback is None:
                fallback = {}
                for entry in re.split(r"\n\s*\n", smart.read(proc / "cpuinfo")):
                    fields = dict(re.findall(r"^(processor|core id|physical id)\s*:\s*(\d+)\s*$",
                                             entry, re.M))
                    if "processor" in fields and "core id" in fields:
                        fallback[int(fields["processor"])] = fields
            info = fallback.get(cpu, {})
            core = info.get("core id")
            package = package or info.get("physical id", "")
            if core is None:
                continue
        key = int(core)
        domains[key].add((package, die))
        if cpu in values:
            groups[key].append(values[cpu])
    # A physical core may have multiple online threads. Never mix dies or sockets.
    return {key: round(sum(speeds) / len(speeds), 1)
            for key, speeds in groups.items() if len(domains[key]) == 1}


ARC_PARTS = ("data_size", "metadata_size", "hdr_size", "l2_hdr_size",
             "dbuf_size", "dnode_size", "bonus_size", "abd_chunk_waste_size")
ARC_KEYS = ("size", "c", "c_min", "c_max", "arc_meta_used") + ARC_PARTS
ABD_KEYS = ("scatter_data_size", "scatter_chunk_waste")
ABD_ORDER = re.compile(r"scatter_order_(0|[1-9][0-9]?)")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")


def kstat_fields(path, keys, orders=False):
    """Only accept unique kstat uint64 values. Never turn bad readings into 0."""
    fields = {}
    for line in smart.read(path).splitlines():
        row = line.split()
        if not row or (row[0] not in keys and not (orders and row[0].startswith("scatter_order_"))):
            continue
        key = row[0]
        value = None
        if (key not in fields and len(row) == 3 and row[1] == "4"
                and re.fullmatch(r"[0-9]{1,20}", row[2])):
            n = int(row[2])
            if n < 2**64:
                value = n
        fields[key] = value
    return fields


def zfs_arc(proc):
    """Read one ARC snapshot. None denotes missing data, never a measured zero."""
    fields = kstat_fields(proc / "spl/kstat/zfs/arcstats", ARC_KEYS)

    # OpenZFS 2.4.4 arc_space_consume(). Keep the raw signed discrepancy
    # since kstats may change between reads. Never derive size from a subtotal.
    def delta(keys):
        if any(fields.get(k) is None for k in ("size", *keys)):
            return None
        return fields["size"] - sum(fields[k] for k in keys)

    return dict(counters_bytes=fields,
                size_minus_eight_parts_bytes=delta(ARC_PARTS),
                size_minus_data_meta_and_waste_bytes=delta(
                    ("data_size", "arc_meta_used", "abd_chunk_waste_size")))


MEM_REQUIRED = ("MemTotal", "MemFree", "AnonPages", "Shmem", "Buffers", "Cached")
MEM_KEYS = MEM_REQUIRED + ("MemAvailable", "Slab", "SReclaimable", "SUnreclaim",
                           "KReclaimable", "PageTables", "SecPageTables", "VmallocUsed")


def meminfo(proc):
    fields = {}
    seen = set()
    for line in smart.read(proc / "meminfo").splitlines():
        key, _, raw = line.partition(":")
        if key not in MEM_KEYS:
            continue
        match = re.fullmatch(r"\s*([0-9]{1,20})\s+kB\s*", raw)
        if match and key not in seen:
            fields[key] = int(match[1]) * 1024
        else:
            fields.pop(key, None)
        seen.add(key)
    return fields


def memory_breakdown(fields, arc_size):
    """Retain the six diagnostic counters for existing API clients."""
    if not all(key in fields for key in MEM_REQUIRED):
        return None
    total, free, anon, shared, buffers, cached = (fields[k] for k in MEM_REQUIRED)
    if total <= 0 or cached < shared:
        return None
    combined_cache = buffers + cached - shared
    residual = total - free - anon - shared - combined_cache
    # Leave unmeasured ARC in the residual. Missing is distinct from a real zero.
    if arc_size is not None:
        if not 0 <= arc_size <= residual:
            return None
        residual -= arc_size
    if residual < 0:
        return None
    return dict(anon_bytes=anon, shared_bytes=shared, buffer_cache_bytes=combined_cache,
                arc_bytes=arc_size, residual_bytes=residual, free_bytes=free)


def memory_details(fields, direct):
    """Supplementary readings for tooltips and the disclosure, never extra bands."""
    details = {}
    if "Buffers" in fields:
        details["buffers_bytes"] = fields["Buffers"]
    if "Cached" in fields and "Shmem" in fields and fields["Cached"] >= fields["Shmem"]:
        details["cache_bytes"] = fields["Cached"] - fields["Shmem"]
    recl, unrecl = fields.get("SReclaimable"), fields.get("SUnreclaim")
    if (recl is not None and unrecl is not None and fields.get("Slab") == recl + unrecl
            and fields.get("KReclaimable", recl) >= recl):
        details.update(slab_reclaimable_bytes=recl, slab_unreclaimable_bytes=unrecl)
    if "PageTables" in fields:
        details["page_tables_bytes"] = fields["PageTables"] + fields.get("SecPageTables", 0)
    if "VmallocUsed" in fields:
        details["vmalloc_bytes"] = fields["VmallocUsed"]
    if direct is not None:
        details["abd_bytes"] = direct
    return details


def abd_pages(before, after, arc):
    """Validate scatter allocations only. The kstats bracket one meminfo/ARC read."""
    if not before and not after:
        return None, "unavailable" if arc else None
    if before != after:
        return None, "changed"
    if any(before.get(key) is None for key in ABD_KEYS) or None in before.values():
        return None, "invalid"
    orders = {}
    for key, count in before.items():
        if key in ABD_KEYS:
            continue
        match = ABD_ORDER.fullmatch(key)
        if not match:
            return None, "invalid"
        orders[int(match[1])] = count
    if not orders or set(orders) != set(range(len(orders))):
        return None, "invalid"
    direct = PAGE_SIZE * sum(count << order for order, count in orders.items())
    waste = before["scatter_chunk_waste"]
    # OpenZFS 2.4.4 accounts for its special zero page in scatter_data_size
    # but not in the order counters. The direct pages already include padding.
    if (before["scatter_data_size"] + waste - direct != PAGE_SIZE or waste > direct
            or arc.get("abd_chunk_waste_size", waste) != waste):
        return None, "invalid"
    return direct, "ok"


def memory_snapshot(proc):
    # Bound the work in the 5 s collector. No vmallocinfo or slab enumeration.
    path = proc / "spl/kstat/zfs/abdstats"
    for attempt in range(3):
        before = kstat_fields(path, ABD_KEYS, orders=True)
        fields = meminfo(proc)
        arc = zfs_arc(proc)
        after = kstat_fields(path, ABD_KEYS, orders=True)
        total = fields.get("MemTotal", 0)
        available = fields.get("MemAvailable", -1)
        breakdown = memory_breakdown(fields, arc["counters_bytes"].get("size"))
        direct, status = abd_pages(before, after, arc["counters_bytes"])
        if direct is not None and direct > total - fields.get("MemFree", 0):
            direct, status = None, "out_of_range"
        if (breakdown is not None and 0 <= available <= total
                and status in (None, "ok", "unavailable")):
            break
        if attempt < 2 and status in ("changed", "invalid", "out_of_range"):
            time.sleep(0.025)
    memory = dict(total_bytes=total or None, used_bytes=None, available_bytes=None,
                  percent=None, breakdown=breakdown)
    details = memory_details(fields, direct)
    if details:
        memory["details"] = details
    if total and 0 <= available <= total:
        used = total - available
        memory.update(used_bytes=used, available_bytes=available,
                      percent=round(100 * used / total, 2))
    if status is not None:
        memory["abd_status"] = status
    return memory, arc


class Monitor:
    def __init__(self, root=SYS):
        self.root = root
        self.proc = root.parent / "proc"
        self.previous_cpu = None
        self.previous_ids = []
        self.history = {}
        self.disk_io = diskio.DiskIO(root)
        self.smart = dict(smart_at=0, disks=[], smart_error="")
        self.identity = dict(product=smart.read(root / "class/dmi/id/product_name"),
                             board=smart.read(root / "class/dmi/id/board_name"),
                             cpu_model=cpu_model(self.proc))

    def resources(self, stat):
        ticks, ids = cpu_sample(stat)
        previous = self.previous_cpu if self.previous_ids == ids else None
        cpu = dict(percent=cpu_percent(previous, ticks), logical_cpus=len(ids),
                   warming_up=ticks is not None and previous is None)
        self.previous_cpu, self.previous_ids = ticks, ids
        speeds = frequency_samples(self.root, self.proc, ids)
        memory, arc = memory_snapshot(self.proc)
        return dict(cpu=cpu, frequency=frequency_summary(speeds),
                    memory=memory), ids, speeds, arc

    def snapshot(self):
        # Share the same /proc/stat read between CPU accounting and boot time.
        stat = smart.read(self.proc / "stat")
        resources, ids, speeds, arc = self.resources(stat)
        sensors = samples(self.root)
        core_ids = {}
        for sensor in sensors:
            if sensor["chip"] == "coretemp" and sensor["kind"] == "temp":
                match = re.fullmatch(r"Core\s+(\d+)", sensor["label"], re.I)
                if match:
                    core_ids[sensor["id"]] = int(match[1])
        counts = collections.Counter(core_ids.values())
        mhz = core_frequencies(self.root, self.proc, ids, speeds) if core_ids else {}
        cache = {}

        def record(key, value):
            points = self.history.get(key, collections.deque(maxlen=600 // INTERVAL))
            points.append(value)
            cache[key] = points
            return list(points)

        for key, item in resources.items():
            item["trend"] = record(key, item["avg_mhz" if key == "frequency" else "percent"])
        memory = resources["memory"]
        # Keep each pair in bytes alongside the ARC sample from this tick.
        # A rounded usage percentage cannot recover the historical capacities.
        for name in ("total", "available"):
            memory[name + "_trend_bytes"] = record("memory_" + name, memory[name + "_bytes"])
        memory["breakdown_trend"] = record("memory_breakdown", memory["breakdown"])
        arc["trend"] = record("arc", arc["counters_bytes"].get("size"))
        if arc["counters_bytes"] or any(value is not None for value in arc["trend"]):
            resources["arc"] = arc
        for s in sensors:
            key = (s["id"], s["label"])
            s["trend"] = record(key, s["value"])
            if s["id"] in core_ids:
                core = core_ids[s["id"]]
                value = mhz.get(core) if counts[core] == 1 else None
                s["freq_mhz"] = value
                s["freq_trend_mhz"] = record((*key, "MHz"), value)
        stamp = int(time.time())
        elapsed, boot_local = host_uptime(self.proc, stat, stamp)
        storage = dict(self.smart, disks=self.disk_io.sample(
            self.smart["disks"], record, self.smart["smart_at"], stamp))
        self.history = cache
        warning = ""
        if not any(s["chip"] == FAN_CHIP for s in sensors):
            warning = "未发现 IT5571 风扇转速通道，请检查 ms03_it5571 模块和内核日志。"
        if any(s["value"] is None for s in sensors):
            warning += " 部分通道暂时不可读。"
        return dict(host=socket.gethostname(), **self.identity, **storage, time=stamp,
                    uptime_seconds=elapsed, boot_time_local=boot_local,
                    resources=resources, sensors=sensors, warning=warning.strip())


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


def local_day_ms():
    """Milliseconds since midnight on the server's local wall clock."""
    ms = time.time_ns() // 1_000_000
    local = time.localtime(ms // 1000)
    return ((local.tm_hour * 60 + local.tm_min) * 60 + local.tm_sec) * 1000 + ms % 1000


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
            # Resolve the system name even before the first collector snapshot.
            host = html.escape(socket.gethostname()).encode("utf-8", "replace")
            body = self.server.page.replace(b"{{local_ms}}", str(local_day_ms()).encode(), 1)
            body = body.replace(b"{{hostname}}", host, 1)
            mime = "text/html; charset=utf-8"
        elif self.path in self.server.icons:
            body, mime = self.server.icons[self.path]
        elif self.path == "/api/status":
            try:
                body = self.server.snapshot.read_bytes()
            except OSError:
                self.send_error(503, "Waiting for collector")
                return
            mime = "application/json; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.path == "/api/status":
            # Use request time, even when the sensor snapshot is stale.
            self.send_header("X-MS03-Local-Ms", str(local_day_ms()))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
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
    logo = PAGE.with_name("favicon.svg").read_bytes()
    ico = PAGE.with_name("favicon.ico")
    # The DEB contains the decoded ICO. A source checkout has its text archive.
    if ico.exists():
        icon = ico.read_bytes()
    else:
        icon = gzip.decompress(base64.b64decode(ico.with_suffix(".ico.gz.b64").read_bytes()))
    address = lan_address(os.environ.get("LAN_IP", "auto").strip())
    http = LanServer((address, port), ReadOnly)
    http.page, http.snapshot = page, snapshot
    http.icons = {"/favicon.ico": (icon, "image/x-icon"),
                  "/favicon.svg": (logo, "image/svg+xml")}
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
        app.previous_cpu, app.previous_ids = cpu_sample(smart.read(app.proc / "stat"))
        start = time.monotonic()
        app.disk_io.prime()
        app.smart = smart.collect()
        # CPU and disk rates both need two samples.
        time.sleep(max(0, 0.25 - (time.monotonic() - start)))
        print(serialize(app.snapshot()).decode())


if __name__ == "__main__":
    main()
