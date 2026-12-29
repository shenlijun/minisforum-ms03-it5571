# SPDX-License-Identifier: GPL-2.0-only
"""Read-only local SMART collection. Device names come from sysfs, never HTTP."""
import json
import os
import re
import subprocess
import time
from pathlib import Path

SMARTCTL = "/usr/sbin/smartctl"
DISK = re.compile(r"(?:sd[a-z]+|hd[a-z]+|nvme[0-9]+n[0-9]+)")
CONTROLLER = re.compile(r"nvme[0-9]+")
# VMD can expose domains wider than the usual four hexadecimal digits.
PCI_BDF = re.compile(r"[0-9a-f]{4,8}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]", re.I)
ATA = {5: "reallocated", 187: "reported", 197: "pending",
       198: "uncorrectable", 199: "crc"}


def read(path):
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def integer(value):
    return value if type(value) is int and value >= 0 else None


def resolve_device(path):
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError):
        # Hot removal or a broken/circular link must not stop the scan.
        return None


def controller_names(path):
    if not path.name.startswith("nvme"):
        return [path.name]
    device = path / "device"
    target = resolve_device(device)
    if target and CONTROLLER.fullmatch(target.name):
        return [target.name]
    # Native multipath: the block device can point to a virtual subsystem.
    # Follow its controller links instead of assuming equal instance numbers.
    if target and target.name.startswith("nvme-subsys"):
        return sorted(p.name for p in device.glob("nvme[0-9]*")
                      if CONTROLLER.fullmatch(p.name) and resolve_device(p))
    return [path.name.rsplit("n", 1)[0]]


def pcie_link(endpoint):
    """Return the current negotiated PCIe generation and lane count."""
    speed = read(endpoint / "current_link_speed")
    lanes = read(endpoint / "current_link_width")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*GT/s(?:\s+PCIe)?", speed)
    if not match or lanes not in {"1", "2", "4", "8", "12", "16", "32"}:
        return None
    generation = {2.5: "1.0", 5: "2.0", 8: "3.0", 16: "4.0",
                  32: "5.0", 64: "6.0", 128: "7.0"}.get(float(match[1]))
    return f"{generation or speed} ×{lanes}"


def identity(root, path, dev):
    device = path / "device"
    candidates = [device, path]
    if CONTROLLER.fullmatch(dev):
        ctrl = root / "class/nvme" / dev
        candidates = [ctrl, device / dev, *candidates, ctrl / "device"]
    serial = ""
    pcie_path = bdf = link = None
    for node in candidates:
        resolved = resolve_device(node)
        if not resolved:
            continue
        if not serial and not PCI_BDF.fullmatch(resolved.name):
            serial = read(node / "serial")[:128]
        if bdf is None:
            # Use the endpoint/host adapter nearest the disk, not a bridge.
            for endpoint in (resolved, *resolved.parents):
                if PCI_BDF.fullmatch(endpoint.name):
                    pcie_path, bdf = str(resolved), endpoint.name.lower()
                    # A SATA/SAS host adapter's link is not the drive's link.
                    if CONTROLLER.fullmatch(dev):
                        link = pcie_link(endpoint)
                    break
        if serial and bdf:
            break
    return dict(serial=serial or None, pcie_path=pcie_path, pci_bdf=bdf, pcie_link=link)


def devices(root):
    # Only whole disks from /sys/block.
    # Inspect the NVMe controller once even with several namespaces.
    seen = set()
    for path in sorted((root / "block").glob("*")):
        name = path.name
        if not DISK.fullmatch(name):
            continue
        if read(path / "device/type") not in ("", "0", "14"):
            continue
        nvme = name.startswith("nvme")
        vendor = read(path / "device/vendor")
        kind = "NVMe" if nvme else ("ATA" if vendor == "ATA" or name.startswith("hd") else "SCSI")
        sectors = read(path / "size")
        # Namespace capacity is not the capacity of its controller.
        size = int(sectors) * 512 if sectors.isdecimal() and not nvme else None
        for dev in controller_names(path):
            if dev in seen:
                continue
            seen.add(dev)
            yield dict(device="/dev/" + dev, model=read(path / "device/model"),
                       _block=(name, read(path / "diskseq")),
                       kind=kind, capacity=size, state="unknown", notes=[], metrics={},
                       hours=None, temp=None, **identity(root, path, dev))


def command(d):
    dev = d["device"]
    if not re.fullmatch(r"/dev/(?:sd[a-z]+|hd[a-z]+|nvme[0-9]+)", dev):
        raise ValueError("unexpected device")
    args = [SMARTCTL, "-j", "-i", "-H", "-A"]
    if d["kind"] != "NVMe":
        # A distinct status for a sleeping drive; do not retry without -n.
        args += ["-n", "standby,3"]
        if d["kind"] == "ATA" and dev.startswith("/dev/sd"):
            args += ["-d", "sat"]
    return args + [dev]


def section(report, key):
    v = report.get(key)
    return v if isinstance(v, dict) else {}


def parse(d, report, rc):
    notes, m = d["notes"], d["metrics"]
    def put(key, v):
        if integer(v) is not None:
            m[key] = v

    proto = section(report, "device").get("protocol")
    if proto in ("NVMe", "ATA", "SCSI"):
        d["kind"] = proto
    model = report.get("model_name") or report.get("scsi_model_name")
    if isinstance(model, str) and model.strip():
        d["model"] = model.strip()[:128]
    serial = report.get("serial_number")
    if not d.get("serial") and isinstance(serial, str) and serial.strip():
        d["serial"] = serial.strip()[:128]
    cap = integer(section(report, "user_capacity").get("bytes"))
    if d["kind"] == "NVMe":
        cap = integer(report.get("nvme_total_capacity")) or cap
    d["capacity"] = cap or d["capacity"]
    d["hours"] = integer(section(report, "power_on_time").get("hours"))
    put("cycles", report.get("power_cycle_count"))
    temp = section(report, "temperature").get("current")
    health = section(report, "smart_status").get("passed")
    nv = section(report, "nvme_smart_health_information_log")
    if d["kind"] == "NVMe":
        if temp is None:
            temp = nv.get("temperature")
        if d["hours"] is None:
            d["hours"] = integer(nv.get("power_on_hours"))
        for key, field in (("critical_warning", "critical_warning"), ("spare", "available_spare"),
                           ("spare_threshold", "available_spare_threshold"), ("used", "percentage_used"),
                           ("media_errors", "media_errors"), ("error_entries", "num_err_log_entries"),
                           ("unsafe", "unsafe_shutdowns"), ("cycles", "power_cycles")):
            m[key] = integer(nv.get(field, m.get(key)))
        for key, field in (("read_tb", "data_units_read"), ("written_tb", "data_units_written")):
            units = integer(nv.get(field))
            m[key] = round(units * 512000 / 1e12, 3) if units is not None else None
        # NVMe reports disjoint warning and critical ranges in minutes.
        # An absent counter is unknown, not a verified zero.
        warning = integer(nv.get("warning_temp_time"))
        critical = integer(nv.get("critical_comp_time"))
        m["hot_minutes"] = (warning + critical
                            if warning is not None and critical is not None else None)
        if m["critical_warning"]:
            notes.append("NVMe 严重警告 0x%02x" % m["critical_warning"])
        if m["media_errors"]:
            notes.append("存在介质错误")
        if (m["used"] or 0) >= 100:
            notes.append("已达到标称写入寿命")
        if m["spare"] is not None and m["spare_threshold"] is not None and m["spare"] < m["spare_threshold"]:
            notes.append("备用空间低于阈值")
    elif d["kind"] == "ATA" or "ata_smart_attributes" in report:
        d["kind"] = "ATA"
        m.update(dict.fromkeys(ATA.values()))
        for attr in section(report, "ata_smart_attributes").get("table") or []:
            if not isinstance(attr, dict):
                continue
            i = attr.get("id")
            val = integer(section(attr, "raw").get("value"))
            if i in ATA:
                m[ATA[i]] = val
            elif i == 9 and d["hours"] is None:
                d["hours"] = val
            elif i == 12 and "cycles" not in m:
                put("cycles", val)
            elif i in (190, 194) and temp is None and val is not None and val <= 125:
                temp = val
        if m["pending"] or m["uncorrectable"]:
            notes.append("存在待处理或不可校正扇区")
        if m["reallocated"] or m["reported"]:
            notes.append("存在重映射扇区或已报告的错误")
        if m["crc"]:
            notes.append("接口 CRC 计数非零，请关注增量")
    else:
        m["grown"] = integer(report.get("scsi_grown_defect_list"))
        put("wear", report.get("scsi_percentage_used_endurance_indicator"))
        for key in ("read", "write"):
            counts = section(section(report, "scsi_error_counter_log"), key)
            m[key + "_errors"] = integer(counts.get("total_uncorrected_errors"))
        if m["grown"] or m["read_errors"] or m["write_errors"]:
            notes.append("存在新增缺陷块或不可校正错误")
        if (m.get("wear") or 0) >= 100:
            notes.append("已达到标称寿命")
    if type(temp) in (int, float) and -60 <= temp <= 150:
        d["temp"] = temp
    # smartctl returns a bitmask, not a yes/no result. Keep useful partial data.
    if health is False or rc & 8:
        notes.append("SMART 总体健康判定失败")
    if rc & 16:
        notes.append("有属性达到故障阈值")
    if rc & 32:
        notes.append("历史属性曾超过阈值")
    if rc & 64:
        notes.append("硬盘错误日志存在记录")
    if rc & 128:
        notes.append("自检日志存在失败记录")
    if rc & 7:
        notes.append("设备访问或部分 SMART 读取失败")
    if health is False or rc & 24 or m.get("critical_warning"):
        d["state"] = "crit"
    elif rc & 3 and health is not True:
        d["state"] = "error"
    elif notes:
        d["state"] = "warn"
    elif health is True:
        d["state"] = "ok"
    else:
        notes.append("设备未提供总体健康判定")
    return d


def probe(d, run=subprocess.run):
    try:
        result = run(command(d), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL, timeout=12, check=False,
                     env={"PATH": "/usr/sbin:/usr/bin", "LC_ALL": "C"})
        if result.returncode == 3 and d["kind"] != "NVMe":
            d.update(state="idle", notes=["本轮跳过休眠盘，未读取 SMART"])
            return d
        if result.returncode < 0:
            raise ValueError("terminated")
        data = json.loads(result.stdout)
        if not isinstance(data, dict):
            raise ValueError("invalid SMART response")
        return parse(d, data, result.returncode)
    except subprocess.TimeoutExpired:
        why = "读取超时"
    except FileNotFoundError:
        why = "缺少 smartmontools"
    except (OSError, ValueError, TypeError, OverflowError):
        why = "设备不可用、权限不足或 SMART 数据格式异常"
    d.update(state="error", notes=[why])
    return d


def collect(root=Path("/sys")):
    available = os.access(SMARTCTL, os.X_OK)
    rows = []
    for item in devices(root):
        if available:
            probe(item)
        else:
            item.update(state="error", notes=["缺少 smartmontools"])
        rows.append(item)
    return {"smart_at": int(time.time()), "disks": rows,
            "smart_error": "" if available else "未找到 /usr/sbin/smartctl，请安装 smartmontools。"}
