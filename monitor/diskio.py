# SPDX-License-Identifier: GPL-2.0-only
"""Read-only block I/O sampling. No device opens or SMART commands."""
import time

import smart

FIELDS = ("read_mbps", "write_mbps", "busy_pct", "read_ms", "write_ms", "iops")
DISPLAY_FIELDS = ("model", "serial", "capacity", "pci_bdf", "pcie_link",
                  "pcie_path", "temp", "hours")


def remember(cache, current, stamp):
    """Keep the original timestamp across misses. Zero is a fresh measurement."""
    missing = cache.copy()
    for key, value in current.items():
        if value is not None and value != "":
            cache[key] = {"value": value, "at": stamp}
            missing.pop(key, None)
    return missing


def counters(path):
    # /sys/block/*/stat uses 512-byte sectors even on 4Kn drives.
    # Exclude field 9 (in flight), which is a gauge, not a counter.
    fields = smart.read(path / "stat").split()
    if len(fields) < 11:
        return None
    try:
        values = tuple(int(fields[i]) for i in (0, 2, 3, 4, 6, 7, 9))
    except ValueError:
        return None
    return values if min(values) >= 0 else None


def read_groups(root):
    """Index whole disks by the same controller identity used for SMART."""
    groups = {}
    for path in (root / "block").glob("*"):
        if not smart.DISK.fullmatch(path.name):
            continue
        names = smart.controller_names(path)
        # A shared multipath namespace cannot be charged to each controller.
        values = counters(path) if len(names) == 1 else None
        key = (path.name, smart.read(path / "diskseq"))
        for name in names:
            groups.setdefault("/dev/" + name, {})[key] = values
    return groups


def interval(previous, current, seconds):
    """Return per-interval telemetry or a gap on reset, reattach or missing counters."""
    if not previous or seconds <= 0 or previous.keys() != current.keys():
        return {}
    deltas = []
    for key, end in current.items():
        start = previous[key]
        if start is None or end is None:
            return {}
        change = tuple(b - a for a, b in zip(start, end))
        if min(change) < 0:
            return {}
        deltas.append(change)

    # Pool times and completions separately for request-weighted latency.
    reads, rsec, rticks, writes, wsec, wticks, busy = map(sum, zip(*deltas))
    # Simultaneous activity across multiple namespaces has no measurable
    # union in block stats. Do not report their sum as controller load.
    known_busy = sum(row[-1] > 0 for row in deltas) <= 1
    return dict(read_mbps=round(rsec * 512 / seconds / 1_000_000, 6),
                write_mbps=round(wsec * 512 / seconds / 1_000_000, 6),
                busy_pct=min(100, round(busy / (10 * seconds), 3)) if known_busy else None,
                read_ms=round(rticks / reads, 6) if reads else None,
                write_ms=round(wticks / writes, 6) if writes else None,
                iops=round((reads + writes) / seconds, 3))


class DiskIO:
    def __init__(self, root):
        self.root = root
        self.previous = {}
        self.last = {}
        self.at = None

    def prime(self):
        self.at = time.monotonic()
        self.previous = read_groups(self.root)

    def sample(self, disks, record, smart_at, stamp):
        now = time.monotonic()
        groups = read_groups(self.root)
        seconds = now - self.at if self.at is not None else 0
        rows, retained = [], {}
        for disk in disks:
            dev = disk["device"]
            group = groups.get(dev, {})
            # Do not put a previous drive's SMART result on a reused /dev node
            # while waiting for the next slow scan. _block is internal only.
            row = disk.copy()
            block = row.pop("_block", None)
            if not group or (block and block[1] and block not in group):
                # Start the new drive's counter baseline only after its identity
                # has been confirmed, even when it reuses the same device name.
                groups.pop(dev, None)
                continue
            members = tuple(sorted(group))
            old_members, cached = self.last.get(dev, (None, {}))
            old_serial = cached.get("fields", {}).get("serial", {}).get("value")
            serial = disk.get("serial")
            replaced = bool(serial and old_serial and serial != old_serial)
            if old_members != members or replaced:
                cached = {}
            retained[dev] = members, cached
            values = {} if replaced else interval(self.previous.get(dev), group, seconds)
            fields = {key: disk.get(key) for key in DISPLAY_FIELDS}
            held = {
                "fields": remember(cached.setdefault("fields", {}), fields, smart_at),
                "metrics": remember(cached.setdefault("metrics", {}), disk.get("metrics", {}), smart_at),
                "io": remember(cached.setdefault("io", {}), values, stamp),
            }
            # Retain raw observations and their original timestamps for API clients.
            if any(held.values()):
                row["last_good"] = {k: v for k, v in held.items() if v}
            serial = cached["fields"].get("serial", {}).get("value")
            identity = ("disk", dev, serial, members)
            io = {key: values.get(key) for key in FIELDS}
            io["trend"] = {key: record((*identity, key), io[key]) for key in FIELDS}
            # A gap can outlive the last raw measurement in the rolling window.
            # Track only fallback values at each tick. A later latency must not
            # replace the value that was in effect at the left edge of the plot.
            carried = {k: held["io"][k]["value"] for k in ("read_ms", "write_ms")
                       if k in held["io"]}
            start = record((*identity, "latency_start"), carried)[0]
            if start:
                io["latency_start"] = start.copy()
            # SMART data is cached for five minutes. Attach fresh I/O to a
            # copy so none of the old snapshots or slow scan results change.
            rows.append(dict(row, io=io))
        self.previous, self.at, self.last = groups, now, retained
        return rows
