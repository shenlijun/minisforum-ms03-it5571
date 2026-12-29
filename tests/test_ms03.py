# SPDX-License-Identifier: GPL-2.0-only
"""Test the DEB payload without loading a module or touching physical hardware."""
from http.client import HTTPConnection
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "monitor"))
import monitor
import smart


class Package(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.pkg = Path(cls.tmp.name) / "deb"
        deb, = (ROOT / "dist").glob("*.deb")
        subprocess.run(["dpkg-deb", "-R", deb, cls.pkg], check=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fs = Path(tmp.name)
        self.log = self.fs / "log"
        self.chip = "sys/class/hwmon/hwmon9/"
        self.write("sys/class/dmi/id/sys_vendor", "Micro Computer (HK) Tech Limited")
        self.write("sys/class/dmi/id/product_name", "MS-03")
        self.write("sys/class/dmi/id/board_name", "PTWSA")
        self.write(self.chip + "name", "ms03_it5571")
        self.write(self.chip + "fan1_input", "0")
        self.write(self.chip + "fan2_input", "1380")
        self.write(self.chip + "pwm1_input", "100")
        self.write("run/systemd/system/marker")
        self.write("lib/modules/test/build/Makefile")
        self.write("lib/modules/next/build/Makefile")
        self.stub("uname", "echo test")
        self.stub("dkms", """
case "$1" in
    status) if [ -f registered ]; then echo 'minisforum-ms03-it5571/0.1.1: added'; fi ;;
    add) touch registered ;;
    remove) rm -f registered ;;
esac""")
        self.stub("sensors", "echo ms03_it5571-isa-0000")
        self.stub("systemctl", "echo 123")
        self.stub("ss", "exit 0")
        self.stub("ms03-sensors", "exit 0")
        self.stub("modprobe", "exit 0")

    def write(self, name, text=""):
        p = self.fs / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text + "\n")
        return p

    def stub(self, command, body):
        self.write("bin/" + command, '#!/bin/sh\necho "' + command +
                   ' $*" >>log\n' + body).chmod(0o755)

    def script(self, path, *args, status=0):
        script = (self.pkg / path).read_text()
        for target in ("/sys/", "/lib/modules/", "/run/systemd/"):
            script = script.replace(target, str(self.fs) + target)
        env = {"PATH": str(self.fs / "bin") + ":/usr/bin:/bin"}
        run = subprocess.run(["sh", "-c", script, path, *args], cwd=self.fs,
                             capture_output=True, env=env, text=True, timeout=10)
        self.assertEqual(run.returncode, status, run.stdout + run.stderr)
        return run.stdout + run.stderr

    def test_payload(self):
        control = (self.pkg / "DEBIAN/control").read_text()
        for dep in ("dkms (", "lm-sensors", "smartmontools", "proxmox-default-headers"):
            self.assertIn(dep, control)
        subprocess.run(["md5sum", "-c", "--quiet", "DEBIAN/md5sums"],
                       check=True, cwd=self.pkg)
        src, = (self.pkg / "usr/src").glob("*/ms03_it5571.c")
        self.assertEqual(src.read_bytes(), (ROOT / "driver" / src.name).read_bytes())
        for unsafe in ("hwmon_pwm", ".write =", "ec_write(", "debugfs", "module_param(force"):
            self.assertNotIn(unsafe, src.read_text())
        self.assertIn('AUTOINSTALL="yes"', (src.parent / "dkms.conf").read_text())
        for file in ("smart.py", "monitor.py", "dashboard.html", "favicon.svg"):
            self.assertEqual((ROOT / "monitor" / file).read_bytes(),
                             (self.pkg / "usr/lib/minisforum-monitor" / file).read_bytes())

    def test_dmi(self):
        self.script("DEBIAN/preinst", "install")
        for field in ("board_name", "sys_vendor", "product_name"):
            f = self.fs / "sys/class/dmi/id" / field
            old = f.read_text()
            f.write_text("unmatched")
            self.script("DEBIAN/preinst", "install", status=1)
            f.write_text(old)

    def test_install_reconfigure_upgrade_remove(self):
        self.write("sys/module/minisforum_it5571/parameters/ms03_ec_temps", "Y")
        self.script("DEBIAN/postinst", "configure", "")
        self.script("DEBIAN/postinst", "configure", "0.0.1")
        log = self.log.read_text()
        self.assertEqual(log.count("dkms add "), 1)
        self.assertEqual(log.count("dkms install "), 4)
        self.assertIn("modprobe -r minisforum_it5571", log)
        self.assertIn("modprobe -b ms03_it5571", log)
        self.assertIn("ms03-sensors", log)
        self.assertEqual(log.count("systemctl enable "), 1)
        self.assertIn("systemctl try-restart ", log)
        self.script("DEBIAN/prerm", "remove")
        self.assertIn(" --all", self.log.read_text())
        self.assertFalse((self.fs / "registered").exists())

    def test_wrong_headers(self):
        (self.fs / "lib/modules/test/build/Makefile").unlink()
        self.assertIn("missing headers", self.script("DEBIAN/postinst", "configure"))
        self.assertNotIn("modprobe -b ms03_it5571", self.log.read_text())
        (self.fs / "lib/modules/next/build/Makefile").unlink()
        self.script("DEBIAN/postinst", "configure", status=1)

    def test_build_failure(self):
        self.stub("dkms", 'if [ "$1" = install ]; then exit 9; fi')
        self.script("DEBIAN/postinst", "configure", status=1)
        self.assertNotIn("systemctl enable", self.log.read_text())

    def test_sensor_check(self):
        tool = "usr/bin/ms03-sensors"
        out = self.script(tool)
        self.assertIn("0 RPM", out)
        self.assertIn("2/3", out)
        self.assertNotIn("EC temperature", out)
        self.assertIn("ms03_it5571-*", self.log.read_text())
        self.stub("sensors", "echo coretemp-isa-0000")
        self.script(tool, status=3)
        for f in (self.fs / self.chip).glob("fan*_input"):
            f.unlink()
        self.script(tool, status=2)
        self.write(self.chip + "name", "other")
        self.script(tool, status=1)

    def test_samples(self):
        m = monitor.Monitor(self.fs / "sys")
        data = m.snapshot()
        self.assertEqual([s["value"] for s in data["sensors"]], [0, 1380])
        self.assertEqual(data["warning"], "")
        self.write(self.chip + "fan1_input", "65535")
        self.assertEqual(m.snapshot()["sensors"][0]["trend"], [0, None])
        self.write(self.chip + "name", "other")
        self.assertIn("IT5571", m.snapshot()["warning"])

    def test_cpu_intervals(self):
        m = monitor.Monitor(self.fs / "sys")
        def sample(counters, ids=(0, 2)):
            self.write("proc/stat", "cpu  " + counters +
                       "".join(f"\ncpu{i}  0 0 0 0 0 0 0 0" for i in ids))
            return m.snapshot()["resources"]["cpu"]
        first = sample("10 0 0 20 0 0 0 0 5 0")
        self.assertTrue(first["warming_up"])
        self.assertIsNone(first["percent"])
        self.assertEqual(first["logical_cpus"], 2)
        # Guest ticks are already in user. Idle and iowait total 60 of 100.
        second = sample("40 0 10 70 10 0 0 0 25 0")
        self.assertEqual(second["trend"], [None, 40.0])
        self.assertEqual(sample("40 0 10 80 10 0 0 0")["percent"], 0)
        self.assertEqual(sample("50 0 10 80 9 0 0 0")["percent"], 100)
        self.assertIsNone(sample("50 0 10 80 9 0 0 0")["percent"])
        self.assertIsNone(sample("1 0 0 0 0 0 0 0")["percent"])
        self.assertTrue(sample("2 0 0 0 0 0 0 0", (0,))["warming_up"])
        self.assertIsNone(sample("bad data")["percent"])

    def test_cpu_identity(self):
        self.write("proc/cpuinfo", "processor : 0\nmodel : 198\nmodel name\t:  \n"
                   "processor : 1\nmodel name\t: Intel(R)   Core(TM)  Ultra 7  255H\n"
                   "processor : 2\nmodel name : other\n")
        app = monitor.Monitor(self.fs / "sys")
        data = json.loads(monitor.serialize(app.snapshot()))
        self.assertEqual(data["product"], "MS-03")
        self.assertEqual(data["board"], "PTWSA")
        self.assertEqual(data["cpu_model"], "Intel(R) Core(TM) Ultra 7 255H")
        (self.fs / "proc/cpuinfo").unlink()
        self.assertEqual(app.snapshot()["cpu_model"], data["cpu_model"])

    def test_missing_cpu_model(self):
        self.assertEqual(monitor.Monitor(self.fs / "sys").snapshot()["cpu_model"], "")
        self.write("proc/cpuinfo", "processor : 0\nmodel : 198\nmodel name :  \ncpu MHz : 2500")
        data = monitor.Monitor(self.fs / "sys").snapshot()
        self.assertEqual(data["cpu_model"], "")
        self.assertEqual(data["resources"]["frequency"]["avg_mhz"], 2500)

    def test_live_frequency(self):
        m = monitor.Monitor(self.fs / "sys")
        self.write("proc/stat", "cpu 1 0 0 0 0 0 0 0\ncpu0 1\ncpu2 0\ncpu10 0")
        base = "sys/devices/system/cpu/cpu"
        self.write(base + "0/cpufreq/cpuinfo_cur_freq", "4200000")
        self.write(base + "0/cpufreq/scaling_cur_freq", "2600000")
        self.write(base + "2/cpufreq/cpuinfo_cur_freq", "<unknown>")
        self.write(base + "2/cpufreq/scaling_cur_freq", "2100000")
        self.write(base + "10/cpufreq/scaling_cur_freq", "0")
        self.write("proc/cpuinfo", "processor : 0\ncpu MHz : 900\n\n"
                   "processor : 1\ncpu MHz : 800\n\nprocessor : 10\ncpu MHz : 1200.000")
        data = m.snapshot()["resources"]["frequency"]
        self.assertEqual(data, dict(avg_mhz=2500, min_mhz=1200, max_mhz=4200,
                                    count=3, trend=[2500]))
        shutil.rmtree(self.fs / "sys/devices")
        self.assertEqual(m.snapshot()["resources"]["frequency"]["trend"], [2500, 1050])
        self.write("proc/cpuinfo", "processor : 0\ncpu MHz : NaN\nprocessor : 2\ncpu MHz : inf")
        self.assertIsNone(m.snapshot()["resources"]["frequency"]["avg_mhz"])

    def add_core(self, index, core, chip="hwmon2", value="41000"):
        base = "sys/class/hwmon/" + chip + "/"
        self.write(base + "name", "coretemp")
        self.write(base + f"temp{index}_label", "Core " + str(core))
        self.write(base + f"temp{index}_input", value)
        return base + f"temp{index}_input"

    def add_cpu(self, logical, core, mhz, package=0, die=0):
        path = f"sys/devices/system/cpu/cpu{logical}/"
        self.write(path + "topology/core_id", str(core))
        self.write(path + "topology/physical_package_id", str(package))
        self.write(path + "topology/die_id", str(die))
        return self.write(path + "cpufreq/scaling_cur_freq", str(mhz * 1000))

    def test_core_overlay_physical_ids(self):
        ids = [0, 4, 8, 12, *range(16, 24), *range(32, 36)]
        self.write("proc/stat", "cpu 1 0 0 0 0 0 0 0" + "".join(f"\ncpu{i} 0" for i in range(16)))
        expected = {}
        for i, core in enumerate(reversed(ids)):
            expected["Core " + str(core)] = 1100 + i * 150
            self.add_cpu(i, core, 1100 + i * 150)
            self.add_core(3 + i * 2, core)
        base = "sys/class/hwmon/hwmon2/"
        self.write(base+"temp1_label", "Package id 0")
        self.write(base+"temp1_input", "46000")
        self.write("sys/class/hwmon/hwmon5/name", "xe")
        self.write("sys/class/hwmon/hwmon5/temp1_label", "Core 4")
        self.write("sys/class/hwmon/hwmon5/temp1_input", "42000")
        m = monitor.Monitor(self.fs / "sys")
        with patch.object(monitor, "frequency_samples", wraps=monitor.frequency_samples) as sample:
            data = json.loads(monitor.serialize(m.snapshot()))
            sample.assert_called_once()
        for v in data["sensors"]:
            if v["chip"] == "coretemp" and v["label"] in expected:
                self.assertEqual(v["freq_mhz"], expected.pop(v["label"]))
                self.assertEqual(v["freq_trend_mhz"], [v["freq_mhz"]])
            else:
                self.assertNotIn("freq_mhz", v)
        self.assertEqual(expected, {})
        self.assertEqual(data["resources"]["frequency"]["avg_mhz"], 2225)

    def test_core_overlay_gaps_history_and_hotplug(self):
        self.write("proc/stat", "cpu 1 0 0 0 0 0 0 0\ncpu2 0\ncpu4 0")
        self.add_cpu(4, 0, 1000)
        speed = self.add_cpu(2, 32, 2100)
        path = self.add_core(6, 32)
        m = monitor.Monitor(self.fs / "sys")
        def read_core():
            return m.snapshot()["sensors"][0]
        self.assertEqual(read_core()["freq_mhz"], 2100)
        speed.write_text("invalid")
        self.assertIsNone(read_core()["freq_mhz"])
        speed.write_text("1600000")
        self.write(path, "?")
        self.assertIsNone(read_core()["value"])
        self.write(path, "46000")
        self.write("proc/stat", "cpu 1 0 0 0 0 0 0 0\ncpu4 0")
        now = read_core()
        self.assertEqual(now["freq_trend_mhz"], [2100, None, 1600, None])
        self.assertEqual(now["trend"], [41, 41, None, 46])
        self.write("proc/stat", "cpu 1 0 0 0 0 0 0 0\ncpu2 0")
        for _ in range(121):
            now = read_core()
        self.assertEqual(now["freq_trend_mhz"], [1600] * 120)
        self.assertEqual(now["trend"], [46] * 120)
        self.add_core(6, 0)
        now = read_core()
        self.assertEqual(now["trend"], [41])
        self.assertEqual(now["freq_trend_mhz"], [None])

    def test_core_topology_fallback_and_ambiguity(self):
        self.write("proc/cpuinfo", "processor : 0\nphysical id : 0\ncore id : 16\ncpu MHz : 1900.0\n\n"
                   "processor : 16\nphysical id : 0\ncpu MHz : 4050\n\n"
                   "processor : 22\nphysical id : 0\ncore id : 16\ncpu MHz : 2100")
        self.add_core(2, 16)
        self.add_core(3, 0)
        m = monitor.Monitor(self.fs / "sys")
        a, b = m.snapshot()["sensors"][:2]
        self.assertEqual(a["freq_mhz"], 2000)
        self.assertIsNone(b["freq_mhz"])
        self.add_core(2, 16, "hwmon4")
        self.assertFalse(any(s.get("freq_mhz") for s in m.snapshot()["sensors"]))
        self.add_cpu(0, 16, 1900, package=1)
        self.add_cpu(22, 16, 2100)
        values = {0:1900, 22:2100}
        for pkg, die in ((1, 0), (0, 1)):
            self.add_cpu(0, 16, 1900, package=pkg, die=die)
            self.assertEqual(monitor.core_frequencies(m.root, m.proc, [0, 22], values), {})

    def test_memory_available(self):
        m = monitor.Monitor(self.fs / "sys")
        self.write("proc/meminfo", "MemTotal: 8388608 kB\nMemFree: 16 kB\n"
                   "MemAvailable: 6291456 kB\nSwapTotal: 1024 kB")
        self.assertEqual(m.snapshot()["resources"]["memory"],
                         dict(total_bytes=8 << 30, used_bytes=2 << 30,
                              available_bytes=6 << 30, percent=25, trend=[25],
                              breakdown=None, breakdown_trend=[None]))
        for info in ("MemTotal: 1 kB", "MemTotal: 1 kB\nMemAvailable: 2 kB",
                     "MemTotal: 0 kB\nMemAvailable: 0 kB"):
            self.write("proc/meminfo", info)
            self.assertIsNone(m.snapshot()["resources"]["memory"]["percent"])
        self.write("proc/meminfo", "MemTotal: 10 kB\nMemAvailable: 0 kB")
        self.assertEqual(m.snapshot()["resources"]["memory"]["percent"], 100)

    def test_memory_composition(self):
        m = monitor.Monitor(self.fs / "sys")
        def sample(free=1024, available=4096, cache=4096, shared=1024, slab=1024):
            self.write("proc/meminfo", f"MemTotal: 16384 kB\nMemFree: {free} kB\n"
                       f"MemAvailable: {available} kB\nCached: {cache} kB\n"
                       f"Shmem: {shared} kB\nBuffers: 512 kB\nSReclaimable: {slab} kB\n"
                       "SwapCached: 7000 kB\nSwapTotal: 12345 kB\nKReclaimable: 8192 kB")
            return m.snapshot()["resources"]["memory"]
        first = sample()
        expected = dict(regular_bytes=9728*1024, shared_bytes=1024*1024,
                        buffers_bytes=512*1024, cache_bytes=4096*1024, free_bytes=1024*1024)
        self.assertEqual(first["breakdown"], expected)
        self.assertEqual(sum(expected.values()), first["total_bytes"])
        self.assertEqual(first["percent"],75)
        self.assertEqual(sample(available=12000)["breakdown"],expected)
        self.assertIsNone(sample(cache=0,shared=3000)["breakdown"])
        self.assertIsNone(sample(free=16000)["breakdown"])
        self.assertEqual(sample()["breakdown_trend"],[expected,expected,None,None,expected])
        for free in range(125):
            row = sample(free=free)
            self.assertEqual(sum(row["breakdown"].values()),row["total_bytes"])
        self.assertEqual(len(row["breakdown_trend"]),120)
        self.assertEqual(row["breakdown_trend"][0]["free_bytes"],5*1024)
        self.assertEqual(row["breakdown_trend"][-1],row["breakdown"])

    def test_zfs_arc_breakdown(self):
        m = monitor.Monitor(self.fs / "sys")
        self.write("proc/meminfo", "MemTotal: 67108864 kB\nMemFree: 8388608 kB\n"
                   "MemAvailable: 16777216 kB\nCached: 10485760 kB\nShmem: 2097152 kB\n"
                   "Buffers: 1048576 kB\nSReclaimable: 1048576 kB\n")
        name = "proc/spl/kstat/zfs/arcstats"
        header = ("16 1 0x01 135 6480 0 0\nname   type  data\nc 4 100\nc_min 4 20\n"
                  "c_max 4 500\nl2_size 4 100000000000\ncompressed_size 4 900\n")
        def sample():
            return m.snapshot()["resources"]["memory"]
        original = sample()
        parts = original["breakdown"]
        self.assertNotIn("arc_bytes", parts)
        for amount in (12 * 2**30 + 17, 0, parts["regular_bytes"]):
            self.write(name, header + f"  size\t 4    {amount}  \ndata_size 4 300\n")
            row = sample()
            self.assertEqual(row["breakdown"], dict(parts, arc_bytes=amount,
                             regular_bytes=parts["regular_bytes"] - amount))
            self.assertEqual(sum(row["breakdown"].values()), row["total_bytes"])
            self.assertEqual(row["breakdown_trend"][-1], row["breakdown"])
            for key in ("percent", "used_bytes", "available_bytes", "total_bytes"):
                self.assertEqual(row[key], original[key])
        for bad in ("", "size 4 -1", "size 4 NaN", "size 4 3.0", "size 4",
                    "size 4 12 34", "size 4 10\nsize 4 20", "size 4 " + "9"*5000,
                    "size 4 18446744073709551616", f"size 4 {parts['regular_bytes']+1}"):
            self.write(name, header + bad)
            self.assertEqual(sample()["breakdown"], parts)
        (self.fs / name).unlink()
        self.assertEqual(sample()["breakdown"], parts)
        self.write(name, header + "size 4 4096")
        recovered = sample()
        self.assertEqual(recovered["breakdown"]["arc_bytes"], 4096)
        self.assertEqual(recovered["breakdown_trend"][1]["arc_bytes"], 12 * 2**30 + 17)

    def test_memory_components_missing(self):
        m = monitor.Monitor(self.fs / "sys")
        self.write("proc/meminfo","MemTotal: 1000 kB\nMemFree: 800 kB\nCached: 80 kB\n"
                   "Shmem: 0 kB\nBuffers: 0 kB\nSReclaimable: 0 kB")
        data=m.snapshot()["resources"]["memory"]
        self.assertIsNone(data["percent"])
        self.assertEqual(data["breakdown"]["regular_bytes"],120*1024)
        self.write("proc/meminfo","MemTotal: 1000 kB\nMemAvailable: 600 kB\nCached: 900 kB")
        data=m.snapshot()["resources"]["memory"]
        self.assertIsNone(data["breakdown"])
        self.assertIsNone(data["breakdown_trend"][-1])
        self.assertEqual(data["percent"],40)

    def test_resource_history_and_unavailable(self):
        m = monitor.Monitor(self.fs / "sys")
        for _ in range(125):
            data = json.loads(monitor.serialize(m.snapshot()))
        for item in data["resources"].values():
            self.assertEqual(item["trend"], [None] * 120)
        self.assertEqual(data["sensors"][1]["value"], 1380)
        self.assertEqual(data["warning"], "")

    def test_fan_only_module(self):
        src, = (self.pkg / "usr/src").glob("*/ms03_it5571.c")
        text = src.read_text()
        self.assertIn("HWMON_CHANNEL_INFO(fan, F_CH, F_CH, F_CH)", text)
        for old in ("ec_read(", "ec_get_handle(", "ms03_ec_temps", "hwmon_temp",
                    "HWMON_CHANNEL_INFO(temp", "HWMON_T_INPUT", "read_temp("):
            self.assertNotIn(old, text)

    def test_legacy_attributes_never_read(self):
        for i in range(1, 5):
            self.write(self.chip + f"temp{i}_input", "42000")
            self.write(self.chip + f"temp{i}_label", f"EC {i}")
        for i, chip in enumerate(("acpitz", "coretemp")):
            hw = f"sys/class/hwmon/hwmon{i}/"
            self.write(hw + "name", chip)
            self.write(hw + "temp1_input", "41000")
        self.write(hw + "temp1_label", "Package id 0")
        with patch.object(smart, "read", wraps=smart.read) as reader:
            data = monitor.Monitor(self.fs / "sys").snapshot()
        for call in reader.call_args_list:
            path = call.args[0]
            if path.parent.name == "hwmon9":
                self.assertFalse(path.name.startswith("temp"), path)
        self.assertEqual([s["chip"] for s in data["sensors"] if s["kind"] == "temp"],
                         ["acpitz", "coretemp"])
        self.assertEqual(data["warning"], "")

    def test_busy_legacy_module(self):
        self.write("sys/module/ms03_it5571/parameters/ms03_ec_temps", "Y")
        self.stub("modprobe", 'if [ "$1" = -r ]; then exit 1; fi')
        info = self.script("DEBIAN/postinst", "configure", "0.1.0-2")
        self.assertIn("modprobe -r ms03_it5571", self.log.read_text())
        self.assertIn("busy", info)
        # Opening any of these legacy inputs would block and time out.
        for i in range(1, 5):
            os.mkfifo(self.fs / self.chip / f"temp{i}_input")
        self.stub("sensors", "echo coretemp-isa-0000")
        output = self.script("usr/bin/ms03-sensors", status=4)
        args, = [line for line in self.log.read_text().splitlines()
                 if line.startswith("sensors ")]
        self.assertIn("coretemp-*", args)
        self.assertIn("acpitz-*", args)
        self.assertNotIn("it5571", args)
        self.assertIn("1380 RPM", output)
        self.assertIn("Reboot", output)

    def test_lan(self):
        ip = "192.168.68.10"
        link = dict(ifname="vmbr0", addr_info=[dict(family="inet", local=ip)])
        with patch.object(monitor, "ip_info", side_effect=[[link], [{"dev": "vmbr0"}]]):
            self.assertEqual(monitor.lan_address(), ip)
        with patch.object(monitor, "ip_info", return_value=[link]):
            for value in ("127.0.0.1", "0.0.0.0", "8.8.8.8", "192.168.68.99"):
                self.assertRaises(ValueError, monitor.lan_address, value)
        link["addr_info"].append(dict(family="inet", local="10.1.1.1"))
        with patch.object(monitor, "ip_info", side_effect=[[link], []]):
            self.assertRaises(ValueError, monitor.lan_address)

    def test_smart(self):
        for ns in ("nvme0n1", "nvme0n2", "sda1", "loop0"):
            self.write("block/" + ns + "/size", "1")
        device, = smart.devices(self.fs)
        self.assertEqual(smart.command(device)[-1], "/dev/nvme0")
        parsed = smart.parse(device, {"smart_status": {"passed": True},
                              "nvme_smart_health_information_log": {"media_errors": 1}}, 0)
        self.assertEqual(parsed["state"], "warn")
        self.assertNotIn("-s", smart.command(device))

    def link(self, name, target):
        path = self.fs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(os.path.relpath(self.fs / target, path.parent))

    def test_nvme_pcie_path(self):
        base = "devices/pci0000:00/0000:00:1c.4/0000:03:00.0/0000:04:00.0/nvme/nvme2"
        self.write(base + "/serial", "  TEST-SN-002  ")
        self.link("class/nvme/nvme2", base)
        for ns in ("nvme2n1", "nvme2n2"):
            self.write(base + "/" + ns + "/size", "8")
            self.link(base + "/" + ns + "/device", base)
            self.link("block/" + ns, base + "/" + ns)
        d, = smart.devices(self.fs)
        self.assertEqual(d["device"], "/dev/nvme2")
        self.assertEqual(d["pci_bdf"], "0000:04:00.0")
        self.assertEqual(d["pcie_path"], str(self.fs / base))
        self.assertEqual(d["serial"], "TEST-SN-002")
        smart.parse(d, {"serial_number": "secondary"}, 0)
        self.assertEqual(d["serial"], "TEST-SN-002")

    def test_nvme_subsystem_controller(self):
        base = "devices/pci0000:00/0000:00:0e.0/pci10000:e0/10000:e1:00.0/nvme/nvme4"
        target = "devices/virtual/nvme-subsystem/nvme-subsys1"
        self.write(base + "/serial", "TEST-VMD")
        self.link(target + "/nvme4", base)
        self.link("block/nvme1n1/device", target)
        d, = smart.devices(self.fs)
        self.assertEqual(d["device"], "/dev/nvme4")
        self.assertEqual(d["pci_bdf"], "10000:e1:00.0")
        self.assertEqual(d["serial"], "TEST-VMD")

    def test_sata_controller_and_smart_serial(self):
        base = "devices/pci0000:00/0000:00:17.0/ata3/host2/target2:0:0/2:0:0:0"
        self.write(base + "/vendor", "ATA")
        self.link("block/sda/device", base)
        d, = smart.devices(self.fs)
        self.assertEqual(d["pci_bdf"], "0000:00:17.0")
        self.assertEqual(d["pcie_path"], str(self.fs / base))
        self.assertIsNone(d["serial"])
        smart.parse(d, {"serial_number": " SATA-TEST  "}, 0)
        self.assertEqual(d["serial"], "SATA-TEST")
        self.assertIn("standby,3", smart.command(d))

    def test_non_pci_and_broken_links(self):
        self.link("block/sda/device", "devices/gone")
        self.link("block/sdb/device", "block/sdb/device")
        self.write("devices/virtual/scsi/0:0:0:0/serial", "SCSI-TEST")
        self.link("block/sdc/device", "devices/virtual/scsi/0:0:0:0")
        disks = list(smart.devices(self.fs))
        self.assertEqual(len(disks), 3)
        self.assertEqual(disks[2]["serial"], "SCSI-TEST")
        for d in disks:
            self.assertIsNone(d["pcie_path"])
            self.assertIsNone(d["pci_bdf"])

    def test_section_headings(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        self.assertEqual(re.findall(r"<h2>(.*?)</h2>", html),
                         ["系统信息", "硬盘健康"])
        for name in ("fanCount", "tempCount", "diskCount", "kind+'Count'"):
            self.assertNotIn(name, html)
        self.assertIn('id="smartTime"', html)

    def test_cpu_overview_and_auxiliary_row(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertIn(".summary-grid,#resources{grid-template-columns:repeat(2,minmax(0,1fr))}",css)
        self.assertEqual(html.count('<div class="summary-panel">'),2)
        self.assertIn('.overviewh3,.tile.label{font-size:15px;font-weight:700;line-height:1.55}',css)
        self.assertIn('.overviewh3,.tile.label{font-size:13px}',css)
        self.assertNotIn('cpu-edge-opacity',html)
        self.assertIn('<h3>内存占用</h3>',html)
        self.assertLess(html.index('id="cpuPlot"'),html.index('id="memoryPlot"'))
        self.assertLess(html.index('id="memoryPlot"'),html.index('id="coreBody"'))
        self.assertLess(html.index('id="cpuPlot"'),html.index('id="coreDetails"'))
        self.assertLess(html.index('id="coreBody"'),html.index('id="resources"'))
        self.assertEqual(html.count('id="cpuPlot"'),1)
        self.assertIn('.overview.reading{display:block;min-width:0;height:var(--plot-height)',css)
        self.assertIn('.stat-row{display:grid;grid-template-columns:repeat(4,minmax(0,1fr))',css)
        panel = html.split('<div class="overview">', 1)[1]
        self.assertLess(panel.index('<h3>CPU信息</h3>'),panel.index('id="cpuNumbers"'))
        self.assertLess(panel.index('id="cpuNumbers"'),panel.index('id="cpuPlot"'))

    def test_memory_bar_layout(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertLess(html.index('id="memoryPlot"'), html.index('id="memoryNumbers"'))
        self.assertLess(html.index('id="memoryNumbers"'), html.index('id="memoryPercent"'))
        self.assertIn(".memory-bar{height:26px;margin-top:12px;border-radius:0;overflow:hidden}", css)
        self.assertIn(".memory-legend{display:flex;flex-wrap:wrap;justify-content:center;", css)
        self.assertIn(".memory-legend.stat{flex:00calc(100%/3);align-items:center", css)
        self.assertIn(".memory-legend.key{justify-content:center;", css)
        self.assertIn(".memory-legend.value{display:flex;align-items:baseline;justify-content:center;", css)
        self.assertIn(".memory-legend.key:before{width:9px;height:9px;border-radius:50%", css)
        for selector in (":root{", ':root[data-theme="light"]{'):
            theme = css.split(selector,1)[1].split("}",1)[0]
            names = ["regular","shared","buffers","cache","arc","free"]
            colors = [theme.split("--mem-"+k+":",1)[1].split(";",1)[0] for k in names]
            self.assertEqual(len(set(colors)),6)

    def test_compact_system_section(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        section = html.split("<section>",1)[1].split("</section>",1)[0]
        self.assertEqual(section.count("<h2>"),1)
        self.assertLess(section.index("<h2>系统信息</h2>"),section.index('<div class="grid summary-grid">'))
        self.assertLess(section.index("<h3>CPU信息</h3>"),section.index('id="resources"'))
        self.assertNotIn("系统资源</h2>",html)
        self.assertIn("--inset:17px",html)
        self.assertIn("flex-direction:column;gap:4px",html)
        self.assertIn("--plot-height:80px",html)
        self.assertIn("padding:7px var(--inset)",html)

    def test_cpu_colors_and_legend(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        swatches = ('usage','frequency','temperature','fan')
        for mode, colors in [
          (':root{', ['50baff','aa8bff','ffae68','3fe0b9']),
          (':root[data-theme="light"]{',['1777cf','7953d4','da6525','00947b'])]:
            theme = css.split(mode,1)[1].split('}',1)[0]
            for name,color in zip(swatches,colors):
                self.assertIn('--cpu-'+name+':#'+color+';',theme)
        for key,name in zip(('cpu','frequency','package','fan'),swatches):
            self.assertIn('.stat.'+key+'.key:before{background:var(--cpu-'+name+')}',css)


    def test_card_titles_and_theme_alpha(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertIn(".disksummary.cell:first-childstrong{font-weight:700}", css)
        self.assertIn(".stat.key{display:flex;align-items:center;gap:7px;font-size:13px;font-weight:500}",css)
        self.assertIn("h2{font-size:17px;font-weight:700}",css)
        keys = ("usage", "frequency", "temperature", "fan", "sensor")
        for root, values in [(":root{", (.70, .62, .64, .68, .64)),
                             (':root[data-theme="light"]{', (.51, .41, .36, .45, .46))]:
            theme = css.split(root,1)[1].split("}",1)[0]
            for key, value in zip(keys, values):
                self.assertAlmostEqual(float(theme.split("--"+key+"-alpha:",1)[1].split(";",1)[0]),value)
                self.assertIn("var(--"+key+"-alpha)",html)
            colors = dict(re.findall(r"--([a-z0-9-]+):(#[0-9a-f]{6})",theme))
            self.assertEqual(colors["peach"], colors["cpu-temperature"])
            self.assertEqual(colors["mint"], colors["cpu-fan"])

    def test_cpu_plot_background(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        dark = css.split(":root{",1)[1].split("}",1)[0]
        light = css.split(':root[data-theme="light"]{',1)[1].split("}",1)[0]
        self.assertIn("--cpu-bg:#273950;",dark)
        self.assertIn("--cpu-bg:#f3f7fc;",light)
        self.assertIn("--memory-bg:#0e192a;",dark)
        self.assertIn(".memory-bar.empty,#memoryPlot.reading{background:var(--memory-bg,var(--cpu-bg))}",css)
        self.assertIn("background:var(--cpu-bg)",css.split(".overview.reading{",1)[1].split("}",1)[0])
        self.assertIn('.overview.readingsvg{height:100%;background:transparent;margin:0}',css)

    def test_square_charts_and_rounded_cards(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertNotIn("--plot-radius", css)
        for selector in (".overview.reading{", ".readingsvg{display:block;", ".memory-bar{"):
            rule = css.split(selector, 1)[1].split("}", 1)[0]
            self.assertIn("border-radius:0;", rule)
            self.assertIn("overflow:hidden", rule)
        for selector, rule in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            if any(key in selector for key in (".reading", ".memory-bar", "#memoryPlot")):
                self.assertNotIn("clip-path:", rule)
                for radius in re.findall(r"border-radius:([^;]+)", rule):
                    self.assertEqual(radius, "0", selector)
        self.assertIn(".summary-panel,.core-body{border:1pxsolidvar(--line);border-radius:12px;", css)

    def test_temperature_grid(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertIn("#temps{grid-template-columns:repeat(4,minmax(0,1fr))}",css)
        self.assertIn("#temps{grid-template-columns:repeat(2,minmax(0,1fr))}",css)
        self.assertIn('@media(max-width:355px){#temps{grid-template-columns:1fr}',css)
        self.assertIn('id="coreDetails" aria-expanded="false" aria-controls="coreBody"',html)
        self.assertIn('id="coreBody" hidden',html)
        self.assertIn('查看详情',html)
        self.assertIn('收起详情',html)
        self.assertIn('grid-column:1/-1',css)
        self.assertIn('#coreDetails[aria-expanded="true"].expand,#coreDetails[aria-expanded="false"].collapse{display:none}',css)

    def test_reading_layout(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertIn('font:15px/1.55system-ui,"MicrosoftYaHei",sans-serif', css)
        self.assertNotIn('monospace', css)
        self.assertIn("grid-template-columns:fit-content(65%)minmax(0,1fr);font-size:13px;column-gap:2ch", css)
        self.assertIn(".tile.label{grid-area:1/1;", css)
        self.assertIn(".reading{display:contents}", css)
        self.assertIn(".reading>div{grid-area:2/1;", css)
        self.assertIn("grid-area:1/2/3/3;", css)
        self.assertIn("#resources.sub{grid-area:3/1/4/-1;margin-top:5px;", css)
        self.assertIn("#resources.tile{--value-gap:9px}", css)
        self.assertIn("--chart-height:72px;--value-height:56px", css)
        self.assertIn("@media(max-width:790px)", css)
        self.assertIn(":root{--chart-height:56px;--value-height:38px}", css)
        self.assertIn("height:var(--chart-height);overflow:hidden", css)
        self.assertIn("#temps.readingsvg{grid-area:3/1;margin:5px00}", css)
        self.assertIn("#resources.readingsvg{grid-area:3/1;margin:5px0}", css)

    def test_borderless_trend_tint(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        plot = "".join(re.search(r"^\.reading svg\{([^}]*)\}",html,re.M)[1].split())
        self.assertIn(".overview.readingsvg{height:100%;background:transparent;margin:0}",css)
        self.assertIn("border-radius:0;", plot)
        self.assertIn(".tile,.disk{border:1pxsolidvar(--line);border-radius:12px;", css)
        self.assertIn("background-color:color-mix(insrgb,currentColorvar(--plot-tint),transparent);", plot)
        for prop in ("box-shadow:", "background-image:", "gradient("):
            self.assertNotIn(prop, plot)
        self.assertNotIn("--rim", css)
        for selector in (":root{", ':root[data-theme="light"]{'):
            theme = css.split(selector, 1)[1].split("}", 1)[0]
            tint = float(re.search(r"--plot-tint:([\d.]+)%", theme)[1])
            self.assertTrue(0 < tint < 20, tint)
        self.assertNotIn("outline:", plot)
        self.assertNotIn("border:", plot)
        self.assertIn(".readingsvg*{pointer-events:none}", css)

    @unittest.skipUnless(shutil.which("node"), "Node.js checks automatic and manual themes")
    def test_server_theme(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        self.assertEqual(re.findall(r'<option value="([a-z]+)">',html), ["auto", "light", "dark"])
        script = html.split("<script>")[1].split("</script>")[0]
        self.assertIn("watchTheme();",script)
        checks = """
const assert=require("node:assert/strict");
const ts=s=>Date.parse('2000-01-01T'+s+'Z')-Date.UTC(2000,0,1);
for(const [time,theme,delay] of [
  ["00:00:00","dark",21600000],["05:59:59.999","dark",1],
  ["06:00:00","light",43200000],["17:59:59.999","light",1],
  ["18:00:00","dark",43200000],["23:59:59","dark",21601000]]){
  assert.deepEqual(serverTheme(ts(time)),{theme,delay});
}
class Events{
  addEventListener(name,fn){this[name]=fn}
}
const window=new Events(),document=new Events(),select=new Events();
document.getElementById=id=>{assert.equal(id,"theme");return select};
document.documentElement={dataset:{localMs:String(ts("05:59:59.995"))}};
let now=111,seq=0,pending=new Map(),saved=null;
const performance={now:()=>now};
Date.now=()=>{throw Error('theme must not read the browser wall clock')};
const setTimeout=(fn,ms)=>{pending.set(++seq,{fn,ms});return seq};
const clearTimeout=id=>pending.delete(id);
const localStorage={getItem:()=>saved,setItem:(_,v)=>{saved=v}};
function check(theme,count=1){
  assert.equal(document.documentElement.dataset.theme,theme);
  assert.equal(pending.size,count);
}
function fire(){
  const {ms,fn}=pending.get(seq);
  assert.ok(ms>0&&ms<=60000);
  now+=ms;pending.delete(seq);fn();
}
watchTheme();check("dark");
assert.equal(select.value,"auto");
assert.equal(pending.get(seq).ms,5);
fire();check("light");
select.value="dark";select.change();check("dark",0);
assert.equal(saved,"dark");
window.pageshow();check("dark",0);
select.value="auto";select.change();check("light");
syncTheme(String(ts("17:59:59.999")));
syncTheme(null);syncTheme("bad");syncTheme("86400000");
document.visibilitychange();check("light");
fire();check("dark");
now+=13*3600000;
window.pageshow();check("light");
window.storage({key:"ms03.theme",newValue:"dark"});check("dark",0);
window.storage({key:"ms03.theme",newValue:"invalid"});check("light");
window.storage({key:null,newValue:null});check("light");
localStorage.setItem=()=>{throw new Error("unavailable")};
select.value="light";select.change();check("light",0);
syncTheme(String(ts("20:00:00")));
document.visibilitychange();check("light",0);
select.value="auto";select.change();check("dark");
syncTheme("0");check("dark");
syncTheme(String(ts("10:00:00")));check("light");
syncTheme(String(ts("23:00:00")));check("dark");
"""
        for zone in ["UTC", "Asia/Shanghai", "America/New_York"]:
            subprocess.run(["node", "-"], input=script.rsplit("refresh();", 1)[0]+checks, text=True,
                           env={**os.environ, "TZ":zone}, check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the packaged charts")
    def test_cpu_plot_left_edge(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();", 1)[0]
        checks = """
const assert=require('node:assert/strict');
class Element{
  constructor(){this.children=[]}
  setAttribute(k,v){this[k]=v}
  append(e){this.children.push(e)}
  replaceChildren(){this.children=[]}
}
const elements={},document={getElementById:id=>elements[id]??=new Element(),
  createElement:()=>new Element(),createElementNS:()=>new Element()};
function render(cpu,frequency=[],pkg=[],fan=[]){
  dashboard({cpu:{trend:Object.freeze(cpu)},frequency:{trend:frequency}},
    [{chip:'coretemp',kind:'temp',label:'Package id 0',trend:pkg},
     {chip:'ms03_it5571',kind:'fan',channel:'fan1',trend:fan}]);
  return by('cpuPlot').children[0];
}
function cpuEdge(values){
  const svg=render(values);
  return trendData.has(svg)?trendData.get(svg)[0].runs.map(r=>r.d).join(''):undefined;
}
for(const values of [[],[null],[null,null],[null,0],[null,null,5]])assert.equal(cpuEdge(values),undefined);
for(let size=2;size<=120;size++){
  const v=Array.from({length:size},(_,i)=>i%17),expected=cpuEdge(v);
  assert.ok(expected.startsWith('M0.00 '));
  assert.equal(cpuEdge([null,...v]),expected);
  assert.equal(cpuEdge([null,null,...v]),expected);
}
assert.equal(cpuEdge([null,0,25,null,50,25,null]),'M0.00 42.00L28.00 31.50M84.00 21.00L112.00 31.50');
const svg=render([0,50,100],[0,2350,4700],[0,50,100],[0,4000,8000]);
const [definitions,areas]=svg.children;
assert.equal(svg.children.length,2);
const colors=['var(--cpu-frequency)','var(--cpu-temperature)','var(--cpu-fan)','var(--cpu-usage)'];
assert.equal(definitions.children.length,4);
assert.deepEqual(areas.children.map(p=>p.fill),colors);
assert(areas.children.every(p=>p.stroke===undefined));
assert.deepEqual(areas.children.map(p=>p.opacity),['var(--frequency-alpha)','var(--temperature-alpha)','var(--fan-alpha)','var(--usage-alpha)']);
assert.equal(areas.children.length,4);
const fade=[[.04,.62,.62],[.80,.46,.38],[.26,.16,.58],[.02,.02,.02]];
for(const [i,mask] of definitions.children.entries()){
  assert.deepEqual(mask.children.slice(1).map(p=>Number(p.opacity)),fade[i]);
  assert.equal(mask.maskUnits,'userSpaceOnUse');
  assert.equal(mask.children[0].fill,'white');
  assert.equal(areas.children[i].mask,'url(#'+mask.id+')');
  assert.equal(areas.children[i].d,'M0.00 42.00L70.00 21.00L140.00 0.00V42H0.00Z');
}
const mixed=render([null,30,40,50],[1700,2700,3700,4700],[40,52],[2200]);
const data=trendData.get(mixed);
assert.deepEqual(data.map(s=>s.history),[[30,40,50],[2.7,3.7,4.7],[null,40,52],[null,null,2200]]);
assert.equal(trendData.get(mixed)[2].runs.map(run=>run.d).join(''),'M70.00 25.20L140.00 20.16');
assert.equal(trendData.get(mixed)[0].runs.map(run=>run.d).join(''),'M0.00 29.40L70.00 25.20L140.00 21.00');
// Zero is a valid usage value, including the first measured interval.
for(let n=3;n<=120;n++){
  const ticks=Array.from({length:n},(_,i)=>i);
  const warming=[null,...ticks.slice(0,-1)];
  const initial=render(warming,ticks.map(i=>i*10),ticks,ticks.map(i=>1000+i));
  const lines=initial.children[1].children;
  assert(lines.every(line=>line.d.startsWith('M0.00 ')));
  assert.deepEqual(trendData.get(initial).map(s=>s.history.length),Array(4).fill(n-1));
  assert.deepEqual(trendData.get(initial).map(s=>s.history[0]),[0,.01,1,1001]);
  assert.deepEqual(trendData.get(initial).map(s=>s.history.at(-1)),[n-2,(n-1)/100,n-1,n+999]);
}
const gap=render([null,20,null,30],[1100,1200,1300,1400],[30,31,32,33],[12,13,14,15]);
assert.deepEqual(trendData.get(gap).map(s=>s.history),[[20,null,30],[1.2,1.3,1.4],[31,32,33],[13,14,15]]);
assert.equal(trendData.get(gap)[0].runs.map(run=>run.d).join(''),'M0.00 33.60M140.00 29.40');
for(const noCpu of [[],[null,null,null],[null,null,5],[8,9]]){
  const available=render(noCpu,[2000,2100,2200]);
  assert.deepEqual(trendData.get(available)[1].history,[2,2.1,2.2]);
}
const above=render([100,125],[1175,5100],[-5,110],[0,8300]);
assert.deepEqual(trendData.get(above).map(item=>item.heights),[[0,0],[.75,0],[1,0],[1,0]]);
const alone=render([],[1175,1175]);
assert.equal(trendData.get(alone)[1].runs.map(run=>run.d).join(''),'M0.00 31.50L140.00 31.50');
assert.equal(alone.children[0].children[0].children.length,1);
assert.equal(trendData.get(alone)[2].runs.map(run=>run.d).join(''),'');
"""
        subprocess.run(["node", "-"], input=script+checks, text=True, check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node.js exercises the packaged dashboard")
    def test_hover_readings(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();", 1)[0]
        checks = r"""
const assert=require('node:assert/strict');
class Element {
  constructor(){this.children=[];this.style={};this.events={}}
  setAttribute(k,v){this[k]=v}
  append(e){this.children.push(e)}
  replaceChildren(){this.children=[]}
  getBoundingClientRect(){return this.rect}
  addEventListener(k,fn){this.events[k]=fn}
}
const elements={},window=new Element(),document=new Element();
let target;
document.getElementById=id=>elements[id]??=new Element();
document.documentElement={clientWidth:320};
document.createElementNS=document.createElement=()=>new Element();
document.elementFromPoint=()=>target;
const tip=by('trendTip'),dot=by('trendDot'),guide=by('trendHover');
tip.offsetWidth=90;tip.offsetHeight=28;guide.hidden=true;
const rect={left:10,top:80,right:310,bottom:136,width:300,height:56};
const chart=(id,n=0)=>by(id).children[n].children[1].children[1];
function move(svg,x,y=100,bounds=rect){
  target=svg;
  svg.rect=bounds;
  document.events.pointermove({target:svg,clientX:x,clientY:y,pointerType:'mouse'});
}
watchTrends();
const summary=()=>by('cpuPlot').children[0];
const temp={chip:'coretemp',kind:'temp',channel:'temp1',label:'Package id 0',value:107.5,trend:[-5,50,107.5]};
const fan={kind:'fan',chip:'ms03_it5571',channel:'fan1',trend:[0,4000,8200],value:8200};
const ssd={...fan,channel:'fan3',value:3000,trend:[0,2510,3000]};
const data={cpu:{trend:[null,0,25,100],percent:100},frequency:{avg_mhz:5100,trend:[700,1000,2350,5100]},
  memory:{trend:[20,67.4,90],percent:90}};
dashboard(data,[fan,ssd,temp]);
const cpu=summary();
move(cpu,10);
assert.equal(guide.hidden,false);
assert.equal(dot.hidden,false);
assert.equal(dot.style.top,'56px');
assert.equal(guide.style.left,'10px');
assert.equal(parseFloat(tip.style.left)+10,8);
assert.equal(tip.textContent,'占用 0.0%\n频率 1.00 GHz\n温度 -5 °C\n风扇 0 RPM');
move(cpu,160);
assert.equal(guide.style.left,'160px');
assert.equal(dot.hidden,false);
assert.equal(dot.style.top,'42px');
assert.equal(dot.style.color,'var(--cpu-usage)');
assert.equal(tip.textContent,'占用 25.0%\n频率 2.35 GHz\n温度 50 °C\n风扇 '+number(4000,' RPM'));
for(const [id,color] of [['frequencyDot','var(--cpu-frequency)'],['packageDot','var(--cpu-temperature)'],['fanDot','var(--cpu-fan)']]){
  assert.equal(by(id).hidden,false);
  assert.equal(by(id).style.top,'28px');
  assert.equal(by(id).style.color,color);
}
move(cpu,310);
for(const id of ['trendDot','frequencyDot','packageDot','fanDot'])assert.equal(by(id).style.top,'0px');
assert.equal(tip.textContent,'占用 100.0%\n频率 5.10 GHz\n温度 107.5 °C\n风扇 '+number(8200,' RPM'));
assert.equal(parseFloat(tip.style.left)+310+tip.offsetWidth,312);
move(by('memoryPlot').children[0],160);
assert.equal(tip.textContent,'67.4%');
assert.ok(Math.abs(parseFloat(dot.style.top)-56*(1-0.674))<1e-6);
for(const id of ['frequencyDot','packageDot','fanDot'])assert.equal(by(id).hidden,true);
move(chart('resources',1),160);
assert.equal(tip.textContent,number(2510,' RPM'));
assert.ok(Math.abs(parseFloat(dot.style.top)-56*(1-2510/8000))<1e-6);
dashboard({cpu:{trend:[null,12,null,24]},frequency:{trend:[1000,1800,2100,2400]}},[]);
move(summary(),160);
assert.equal(dot.hidden,true);
assert.ok(tip.textContent.startsWith('占用 无数据\n频率 2.10 GHz'));
dashboard({cpu:{percent:0,trend:[0,33.3,66]}},[]);
move(cpu,160);
target=summary();target.rect=rect;
restoreTrend();
assert.ok(tip.textContent.startsWith('占用 33.3%'));
assert.ok(tip.textContent.endsWith('风扇 无数据'));
assert.equal(guide.hidden,false);
target=null;
window.events.scroll();assert.equal(guide.hidden,true);
for(const [dispatcher,key] of [[window,'blur'],[document,'pointerleave'],[document,'pointercancel'],[document,'keydown'],[by('coreDetails'),'click']]){
  move(cpu,160);assert.equal(guide.hidden,false);
  dispatcher.events[key]({key:'Escape'});assert.equal(guide.hidden,true);
}
move(cpu,160);move(new Element(),160);assert.equal(guide.hidden,true);
const core={...temp,label:'Core 12',value:52,trend:[42,null,50,52],
            freq_mhz:4900,freq_trend_mhz:[2350,4700,null,4900]};
dashboard(data,[temp,core,ssd]);
const overlay=chart('temps',0),speedDot=by('frequencyDot');
assert.equal(by('coreLegend').hidden,false);
assert.equal(by('temps').children[0].children[0].textContent,'P-Core 4');
assert.equal(by('temps').children[0].children[1].children[0].children[2].textContent,'4.90');
assert.equal(overlay.children.length,2);
for(const [i,layer] of overlay.children.entries()){
  assert.equal(layer.opacity,'var(--sensor-alpha)');
  const [fill,edge]=layer.children;
  assert.equal(fill.fill,['var(--core-freq)',ink.pink][i]);
  assert.equal(edge.stroke,fill.fill);
  assert.equal(edge['stroke-width'],'1.2');
  for(const path of [fill,edge]){
    for(const k of ['opacity','fill-opacity','stroke-opacity'])assert.equal(path[k],undefined);
  }
}
assert.equal(overlay.children[0].children[0].d,'M0.00 21.00L46.67 0.00V42H0.00ZM140.00 0.00V42H140.00Z');
assert.equal(overlay.children[0].children[1].d,'M0.00 21.00L46.67 0.00M140.00 0.00');
assert.deepEqual(trendData.get(overlay)[1].history,[2.35,4.7,null,4.9]);
for(const [x,t,missing,speedY] of [[10,'温度 42 °C · 频率 2.35 GHz',false,28],
    [110,'温度 无数据 · 频率 4.70 GHz',true,0],[210,'温度 50 °C · 频率 无数据',false,null],
    [310,'温度 52 °C · 频率 4.90 GHz',false,0]]){
  move(overlay,x);assert.equal(tip.textContent,t);assert.equal(dot.hidden,missing);
  assert.equal(speedDot.hidden,speedY===null);
  if(speedY!==null)assert.equal(speedDot.style.top,speedY+'px');
}
move(chart('resources',1),160);
assert.equal(speedDot.hidden,true);
dashboard({},[{...core,trend:[null,null],freq_trend_mhz:[1000,1400]}]);
move(chart('temps'),310);
assert.equal(tip.textContent,'温度 无数据 · 频率 1.40 GHz');
dashboard({},[{...core,freq_mhz:null,freq_trend_mhz:[null,null,null,null]}]);
move(chart('temps'),310);
assert.equal(tip.textContent,'温度 52 °C · 频率 无数据');
assert.equal(by('temps').children[0].children[1].children[0].children[2].textContent,'—');
dashboard({},[temp]);assert.equal(by('coreLegend').hidden,true);
const sample=(r,s,b,c,f)=>({regular_bytes:r*2**20,shared_bytes:s*2**20,buffers_bytes:b*2**20,
  cache_bytes:c*2**20,free_bytes:f*2**20});
const a=sample(400,100,50,200,250),b=sample(500,100,10,190,200);
const arc={...a,regular_bytes:280*2**20,arc_bytes:120*2**20};
const zeroArc={...a,arc_bytes:0};
const memoryBox=by('memoryPlot'), legend=by('memoryNumbers');
const legendText=()=>legend.children.map(e=>e.children[0].textContent);
const values=()=>legend.children.map(e=>e.children[1].children.map(k=>k.textContent).join(' '));
function checkBar(keys,shares){
  const bar=memoryBox.children[0];
  assert.equal(memoryBox.className,'memory-bar');
  assert.equal(bar.viewBox,'0 0 100 1');
  assert.equal(bar.role,'img');
  assert.equal(bar.children.length,keys.length);
  assert.equal(trendData.has(bar),false);
  let x=0;
  for(const [i,part] of bar.children.entries()){
    assert.equal(part.fill,'var(--mem-'+keys[i]+')');
    assert.equal(+part.x,x);
    assert.equal(+part.width,shares[i]);
    assert.equal(+part.height,1);
    assert.equal(part.stroke,undefined);
    assert.ok(part.children[0].textContent.endsWith(shares[i].toFixed(1)+'%'));
    assert.ok(bar['aria-label'].includes(part.children[0].textContent));
    x+=+part.width;
  }
  assert.equal(x,100);
}
const plainKeys=['regular','shared','buffers','cache','free'];
const arcKeys=['regular','shared','buffers','cache','arc','free'];
dashboard({memory:{breakdown:a,percent:58,total_bytes:1000*2**20,used_bytes:580*2**20,
  available_bytes:420*2**20}},[]);
assert.deepEqual(legendText(),['常规','共享','缓冲','缓存','空闲']);
assert.deepEqual(values(),['400 MiB','100 MiB','50 MiB','200 MiB','250 MiB']);
assert.equal(by('memoryMeta').textContent,'可用 0.41 GiB');
assert.equal(by('memoryPercent').textContent,'占用率 58.0%');
checkBar(plainKeys,[40,10,5,20,25]);
assert.match(legend.children[4].title,/空闲 250 MiB · 25.0%/);
assert.match(legend.children[4].title,/MemFree/);
assert.deepEqual(capacity(2**30),{value:'1.00',unit:'GiB'});
assert.deepEqual(capacity(0),{value:'0',unit:'B'});
assert.equal(memorySample({...a,free_bytes:-1}),null);
assert.equal(memorySample({...a,shared_bytes:null}),null);
assert.equal(memorySample(sample(0,0,0,0,0)),null);
assert.equal(memorySample({...a,arc_bytes:-1}),null);
memoryPanel({breakdown:arc,breakdown_trend:[a,b,null],percent:58});
assert.deepEqual(legendText(),['常规','共享','缓冲','缓存','ZFS ARC','空闲']);
assert.deepEqual(values(),['280 MiB','100 MiB','50 MiB','200 MiB','120 MiB','250 MiB']);
checkBar(arcKeys,[28,10,5,20,12,25]);
assert.match(legend.children[4].title,/ZFS ARC 120 MiB · 12.0%/);
assert.equal(by('memoryPercent').textContent,'占用率 58.0%');
memoryPanel({breakdown:zeroArc});
assert.equal(values()[4],'0 B');
checkBar(plainKeys,[40,10,5,20,25]);
memoryPanel({breakdown:a,breakdown_trend:[arc,arc,a]});
assert.equal(values()[4],'—');
assert.equal(values()[5],'250 MiB');
checkBar(plainKeys,[40,10,5,20,25]);
memoryPanel({breakdown:null,breakdown_trend:[arc,null],trend:[10,20]});
assert.equal(memoryBox.children[0].textContent,'暂无内存分项数据');
assert.deepEqual(values(),Array(6).fill('—'));
memoryPanel({breakdown:b,breakdown_trend:[a,b]});
assert.equal(legend.children.length,5);
checkBar(plainKeys,[50,10,1,19,20]);
assert.doesNotMatch(memoryBox.children[0]['aria-label'],/ARC/);
memoryPanel({breakdown:sample(0,0,0,0,250)});
checkBar(['free'],[100]);
memoryPanel({breakdown:sample(250,0,0,0,0)});
checkBar(['regular'],[100]);
by('coreBody').hidden=true;
by('coreDetails').events.click();
assert.equal(by('coreDetails')['aria-expanded'],'true');
assert.equal(by('coreBody').hidden,false);
dashboard(data,[fan,ssd,temp]);
assert.equal(by('coreBody').hidden,false);
by('coreDetails').events.click();
assert.equal(by('coreBody').hidden,true);
assert.equal(by('coreDetails')['aria-expanded'],'false');
const all=Array.from({length:120},(_,i)=>i%101);
dashboard({cpu:{trend:all}},[]);
for(let i=0;i<120;i++){
  move(summary(),10+300*i/119);
  assert.equal(tip.textContent.split('\n')[0],'占用 '+all[i].toFixed(1)+'%');
}
"""
        subprocess.run(["node", "-"], input=script+checks, text=True, check=True, timeout=10)

    def test_trend_contrast(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        themes = [html.split(k, 1)[1].split("}", 1)[0] for k in (":root{", ':root[data-theme="light"]{')]
        inks = re.findall(r"var\(--([a-z]+)\)", re.search(r"const ink=\{([^}]+)\}", html)[1])
        self.assertEqual(len(set(inks)), 7)

        def luminance(color):
            def linear(v):
                return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
            r, g, b = (linear(v / 255) for v in bytes.fromhex(color[1:]))
            return 0.2126 * r + 0.7152 * g + 0.0722 * b

        for i, theme in enumerate(themes):
            palette = dict(re.findall(r"--([a-z0-9-]+):(#[0-9a-f]{6})", theme))
            self.assertEqual(len({palette[k] for k in inks}), 7)
            def contrast(fg,bg):
                a,b = sorted([luminance(palette[fg]), luminance(palette[bg])])
                return (b+.05)/(a+.05)
            for key in ["fg","muted","ok","warn","crit","core-freq"]:
                for bg in ("bg","bg2","bg3","tip"):
                    self.assertGreaterEqual(contrast(key,bg),4.5,(key,bg))
            for key in inks:
                self.assertGreaterEqual(contrast(key,"bg2"),3.0 if i else 4.5,key)
            for key in ("cpu-usage","cpu-frequency","cpu-temperature","cpu-fan",
                        "mem-regular","mem-shared","mem-buffers","mem-cache","mem-arc","mem-free-dot"):
                self.assertGreaterEqual(contrast(key,"bg2"),3.0 if i else 4.5,key)

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the dashboard check at release time")
    def test_dashboard(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();", 1)[0]
        # Run the actual packaged render functions with an in-memory DOM.
        checks = """
const assert=require("node:assert/strict");
class Element {
  constructor(){this.children=[];this.dataset={}}
  setAttribute(k,v){this[k]=v}
  append(e){this.children.push(e)}
  replaceChildren(){this.children=[]}
  get childElementCount(){return this.children.length}
  querySelectorAll(){return this.children.filter(e=>e.open)}
}
const page={};
const document={createElement:()=>new Element(),createElementNS:()=>new Element(),
    getElementById:id=>page[id]??=new Element()};
const top=()=>by('cpuNumbers').children;
const labels=id=>by(id).children.map(c=>c.children[0].textContent);
const values=()=>top().map(c=>c.children[1].children[0].textContent);
const pathsOf=svg=>{
  assert.equal(svg.children.length,1);
  const layer=svg.children[0];
  assert.equal(layer.opacity,'var(--sensor-alpha)');
  assert.equal(layer.children.length,2);
  return layer.children;
};
const topEdge=card=>pathsOf(card.children[1].children[1])[1].d;
const fan=n=>({kind:'fan',chip:'ms03_it5571',channel:'fan'+n,label:'PTWSA TACH'+n,value:1300,trend:[1320,1300]});
const temp=(chip,n,label)=>({kind:'temp',chip,channel:'temp'+n,label,value:51,trend:[50,51]});
const ec=n=>temp('ms03_it5571',n,'EC '+n);
const core=(id,n)=>temp('coretemp',n,'Core '+id);
const acpi=temp('acpitz',1,'temp1'),pkg=temp('coretemp',1,'Package id 0');
const gpu=temp('xe',1,'GPU');
const sources=[{...fan(3),value:2510},{...fan(2),value:1750},{...fan(1),label:'fan1',value:2103},pkg,acpi];
const r={cpu:{percent:0,logical_cpus:16,trend:[25,null,0]},
  frequency:{avg_mhz:3250,min_mhz:800,max_mhz:5100,trend:[3000,3250]},
  memory:{percent:25,total_bytes:8*2**30,used_bytes:2*2**30,trend:[25,25]}};
dashboard();
assert.deepEqual(values(),['—','—','—','—']);
assert.equal(by('cpuPlot').children[0].className,'empty');
dashboard({cpu:{warming_up:true}},[fan(2),ec(1)]);
assert.equal(top()[0].title,'等待下一次采样');
assert.equal(top()[3].title,'未检测到');
assert.equal(by('resources').children[0].children[1].children[0].children[0].textContent,'—');
assert.equal(by('temps').children[0].className,'empty');
assert.equal(by('otherTemps').children.length,0);
const disclosure=by('coreBody');
disclosure.hidden=false;
dashboard(r,sources);
assert.deepEqual(labels('cpuNumbers'),['占用','频率','温度','风扇']);
assert.deepEqual(labels('resources'),['ACPI 温度','SSD 风扇']);
assert.equal(by('coreBody'),disclosure);
assert.equal(disclosure.hidden,false);
assert.deepEqual(values(),['0.0','3.25','51',number(2103)]);
assert.match(by('cpuMeta').textContent,/16 个逻辑 CPU/);
assert.match(by('frequencyRange').textContent,/0.80–5.10 GHz/);
const [board,ssd]=by('resources').children;
assert.equal(by('memoryTotal').textContent,'已用 2.00 / 8.00 GiB');
assert.equal(pathsOf(by('memoryPlot').children[0])[1].d,'M0.00 31.50L140.00 31.50');
assert.equal(topEdge(ssd),'M0.00 35.07L140.00 35.18');
assert.equal(topEdge(board),'M0.00 21.00L140.00 20.58');
assert.equal(ssd.children[1].children[0].children[0].textContent,number(2510));
assert.equal(sources[0].label,'PTWSA TACH3');
const overview=by('cpuPlot').children[0];
assert.deepEqual(trendData.get(overview).map(s=>s.color),['var(--cpu-usage)','var(--cpu-frequency)','var(--cpu-temperature)','var(--cpu-fan)']);
assert.match(overview.children[1].children[3].d,/^M[^L]+ZM/);
const stroke=card=>{
 const row=card.children[1];
 const [area,edge]=pathsOf(row.children[1]);
 for(const p of [area,edge])for(const k of ['opacity','fill-opacity','stroke-opacity'])assert.equal(p[k],undefined);
 assert.equal(edge['stroke-width'],'1.2');
 assert.equal(area.fill,edge.stroke);
 assert.equal(row.children[1].color,area.fill);
 assert.equal(edge.fill,'none');
 assert.equal(edge['vector-effect'],'non-scaling-stroke');
 return edge.stroke;
};
assert.deepEqual([board,ssd].map(stroke),[ink.peach,ink.mint]);
function plot(values,unit='%'){
  const box=new Element();
  trend(box,values,ink.mint,unit);
  return box.children[0];
}
for(const values of [[],[null,null],[0],[null,21,null]])assert.equal(plot(values),undefined);
const split=plot([0,25,null,50,25]);
assert.equal(pathsOf(split)[0].d,'M0.00 42.00L35.00 31.50V42H0.00ZM105.00 21.00L140.00 31.50V42H105.00Z');
assert.equal(pathsOf(split)[1].d,'M0.00 42.00L35.00 31.50M105.00 21.00L140.00 31.50');
assert.equal(split['aria-label'],'最低 0，最高 50');
assert.equal(pathsOf(plot([0,0]))[1].d,'M0.00 42.00L140.00 42.00');
assert.equal(pathsOf(plot([2500,2500],'RPM'))[0].d,'M0.00 28.88L140.00 28.88V42H0.00Z');
const gaps=plot([null,15,20,NaN,null,Infinity,15,10,null]);
assert.equal(pathsOf(gaps)[0].d,'M17.50 35.70L35.00 33.60V42H17.50ZM105.00 35.70L122.50 37.80V42H105.00Z');
assert.equal((pathsOf(plot(Array(120).fill(42)))[1].d.match(/L/g)||[]).length,119);
const ids=[0,4,8,12,16,17,18,19,20,21,22,23,32,33,34,35];
const physical=ids.map((id,i)=>Object.freeze({...core(id,30-i),value:30+i,trend:[29+i,30+i]}));
const expected=['P-Core 1','P-Core 2','P-Core 3','P-Core 4',
  'E-Core 1','E-Core 2','E-Core 3','E-Core 4','E-Core 5','E-Core 6','E-Core 7','E-Core 8',
  'L-Core 1','L-Core 2','L-Core 3','L-Core 4'];
for(const missing of [null,acpi,pkg]){
  const inputs=[...sources,...physical,gpu,ec(1)].filter(x=>x!==missing);
  dashboard(r,inputs.reverse());
  assert.deepEqual(labels('temps'),expected);
  assert.deepEqual(labels('otherTemps'),['GPU']);
  assert.equal(by('resources').children[0].className.includes('absent'),missing===acpi);
  assert.equal(values()[2],missing===pkg?'—':'51');
  assert.deepEqual(by('temps').children.map(stroke),Array(16).fill(ink.pink));
  for(const [i,s] of physical.entries()){
    const row=by('temps').children[i].children[1];
    assert.equal(row.children[0].children[0].textContent,number(s.value));
    assert.equal(trendData.get(row.children[1])[0].history,s.trend);
    assert.equal(s.label,'Core '+ids[i]);
  }
}
disclosure.hidden=true;
dashboard(r,[physical[15],physical[6],physical[1],temp('xe',1,'Core 16'),ec(3)]);
assert.deepEqual(labels('temps'),['P-Core 2','E-Core 3','L-Core 4']);
assert.deepEqual(labels('otherTemps'),['Core 16']);
assert.equal(disclosure.hidden,true);
dashboard(r,[{...fan(1),value:0},{...fan(3),value:null},core(5,2),ec(4),acpi]);
assert.equal(values()[3],'0');
assert.equal(by('resources').children[1].children[2].textContent,'读取失败');
assert.deepEqual(labels('temps'),['Core 5']);
dashboard({},[{...acpi,value:-5,trend:[-5,-5]},{...pkg,value:106.5,trend:[-5,50,106.5]}]);
assert.equal(topEdge(by('resources').children[0]),'M0.00 42.00L140.00 42.00');
assert.equal(values()[2],'106.5');
assert.equal(trendData.get(by('cpuPlot').children[0])[2].runs[0].d,'M0.00 42.00L70.00 21.00L140.00 0.00');
const disk={device:'/dev/nvme1',kind:'NVMe',notes:[],metrics:{},serial:'<SN>',
            pci_bdf:'0000:04:00.0',pcie_path:'/sys/devices/pci0000:00/0000:04:00.0'};
const render=t=>disks({smart_at:t,disks:[disk]});
render(1);
const panel=()=>by('drives').children[0];
const info=()=>panel().children[1].children[0].children.map(e=>e.children[1].textContent);
assert.deepEqual(info(),[disk.serial,disk.pci_bdf,disk.pcie_path]);
panel().open=true;
disk.serial=disk.pci_bdf=disk.pcie_path=null;
render(2);
assert.equal(panel().open,true);
assert.deepEqual(info(),['—','—','—']);
// Refresh from a new snapshot, a missing model and a pre-upgrade snapshot.
const snapshot={host:'pve01',product:'MS-03',board:'PTWSA',time:Date.now()/1000,
                sensors:[],smart_at:0,disks:[]};
const fetch=async()=>({ok:true,headers:{get:()=>null},json:async()=>snapshot});
const setTimeout=()=>{};
(async()=>{
  for(const [model,display] of [
    ['Intel(R) Core(TM) Ultra 7 255H','Intel Core Ultra 7 255H'],
    [' Intel (R)  Core (TM) i7-12700H  ','Intel Core i7-12700H'],
    ['Intel(r)Core(tm) Ultra 9 (ES)','Intel Core Ultra 9 (ES)'],
    ['AMD Ryzen 7 7840U','AMD Ryzen 7 7840U'],
    ['(R) (TM)',''],['',''],[null,''],[undefined,'']
  ]){
    snapshot.cpu_model=model;
    await refresh();
    assert.equal(by('live').textContent,'监视中');
    assert.equal(by('host').textContent, 'pve01  /  MS-03'+(display?'  /  '+display:''));
    assert.equal(snapshot.cpu_model,model);
    assert.equal(document.title,'pve01 · 硬件监控');
  }
})().catch(error=>{console.error(error);process.exitCode=1});
"""
        subprocess.run(["node", "-"], input=script+checks, text=True, check=True, timeout=10)

    def start_http(self):
        status = self.fs / "status.json"
        with patch.object(monitor, "lan_address", return_value="127.0.0.1"):
            http = monitor.server(0, status)
        self.addCleanup(http.server_close)
        worker = threading.Thread(target=http.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(http.shutdown)
        return http, status

    def test_host_clock(self):
        # Change TZ in isolated processes, not in the HTTP worker threads.
        snippet = """
import monitor,time
from unittest.mock import patch
time.tzset()
with patch.object(time,'time_ns',return_value=1798761600123456789):
    print(monitor.local_day_ms())
"""
        for zone,expected in [("UTC0", 0), ("CST-8", 8), ("EST5", 19), ("IST-5:30", 5.5)]:
            run = subprocess.run([sys.executable, "-B", "-c", snippet], check=True, capture_output=True,
                                 cwd=self.pkg / "usr/lib/minisforum-monitor",
                                 env={**os.environ, "TZ":zone}, text=True, timeout=10)
            self.assertEqual(int(run.stdout), expected*3600000+123)

    def test_served_clock(self):
        http, status = self.start_http()
        monitor.publish({"time": 1}, status)
        with patch.object(monitor, "local_day_ms", side_effect=[21599999,21600000,64800000]):
            for path,expected in [("/", "21599999"), ("/api/status","21600000"), ("/api/status","64800000")]:
                conn = HTTPConnection(*http.server_address, timeout=3)
                conn.request("GET",path)
                response = conn.getresponse()
                body = response.read().decode()
                conn.close()
                self.assertEqual(response.status, 200)
                if path == "/":
                    self.assertIn(f'data-local-ms="{expected}"',body)
                    self.assertNotIn("{{local_ms}}",body)
                else:
                    self.assertEqual(response.getheader("X-MS03-Local-Ms"),expected)
                    self.assertEqual(json.loads(body), {"time":1})

    def test_http(self):
        http, status = self.start_http()
        def request(method, path):
            conn = HTTPConnection(*http.server_address, timeout=3)
            conn.request(method, path)
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
            return resp.status, body
        self.assertIn(b"MS-03", request("GET", "/")[1])
        self.assertEqual(request("GET", "/api/status")[0], 503)
        monitor.publish({"ok": True}, status)
        self.assertTrue(json.loads(request("GET", "/api/status")[1])["ok"])
        self.assertEqual(request("POST", "/api/status")[0], 405)
        self.assertEqual(request("GET", "/../etc/passwd")[0], 404)
        self.assertFalse(http.verify_request(None, ("8.8.8.8", 1)))

    def test_host_title(self):
        http, _ = self.start_http()
        app = monitor.Monitor(self.fs)
        for name, expected in [("pve01", "pve01"), ("node2.lan", "node2.lan"),
                               ("a&b<test>", "a&amp;b&lt;test&gt;")]:
            with patch.object(monitor.socket, "gethostname", return_value=name):
                self.assertEqual(app.snapshot()["host"], name)
                conn = HTTPConnection(*http.server_address, timeout=3)
                conn.request("GET", "/", headers={"Host": "192.168.1.25:9571"})
                res = conn.getresponse()
                page = res.read().decode()
                conn.close()
                self.assertEqual(res.status, 200)
                self.assertIn(f"<title>{expected} · 硬件监控</title>", page)
                self.assertIn("img-src 'self'", res.getheader("Content-Security-Policy"))
                self.assertIn('rel="icon" type="image/x-icon" href="/favicon.ico"', page)
                self.assertIn('<img class="logo" src="/favicon.svg"', page)

    def test_dashboard_icons(self):
        http, _ = self.start_http()
        assets = self.pkg / "usr/lib/minisforum-monitor"
        for file, mime in [("favicon.ico", "image/x-icon"), ("favicon.svg", "image/svg+xml")]:
            expected = (assets / file).read_bytes()
            if file.endswith(".ico"):
                self.assertEqual(hashlib.sha256(expected).hexdigest(),
                                 "1a3024229861d0ddeabd6b8c04585d05406345fef32cf73a16f416908acba720")
            else:
                self.assertIn(b'stroke="#00A6D6"', expected)
            for method in ("GET", "HEAD"):
                conn = HTTPConnection(*http.server_address, timeout=3)
                conn.request(method, "/" + file)
                res = conn.getresponse()
                body = res.read()
                conn.close()
                self.assertEqual(res.status, 200)
                self.assertEqual(res.getheader("Content-Type"), mime)
                self.assertEqual(int(res.getheader("Content-Length")), len(expected))
                self.assertEqual(body, expected if method == "GET" else b"")
