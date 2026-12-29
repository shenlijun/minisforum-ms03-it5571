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
import diskio


# Check the actual grid children emitted by the packaged script in both DOM mocks.
TIP_CHECKS = r"""
function tipText(tip) {
  const cells=Array.from(tip.children);
  if(cells.length===1){
    assert.equal(tip.className,'');
    assert.equal(cells[0].className,'tip-value');
    return cells[0].textContent;
  }
  assert.equal(tip.className,'multi');
  assert.ok(cells.length>=3 && cells.length%3===0);
  const rows=[];
  for(let i=0;i<cells.length;i+=3){
    const [name,colon,value]=cells.slice(i,i+3);
    assert.deepEqual([name.className,colon.className,value.className],
                     ['tip-name','tip-colon','tip-value']);
    assert.equal(colon.textContent,'：');
    const parts=Array.from(name.children,e=>e.textContent);
    const label=parts.join('');
    if(label==='I/O负载')assert.deepEqual(parts,['I/O','负','载']);
    else if(label==='实时IOPS')assert.deepEqual(parts,['实','时','IOPS']);
    else assert.deepEqual(parts,[...label]);
    rows.push(label+colon.textContent+value.textContent);
  }
  return rows.join('\n');
}
"""


# Check the knots separately from the Bézier controls, including discontinuities.
PLOT_CHECKS = r"""
function knots(path){
  assert(!/NaN|Infinity|L/.test(path));
  const fmt=new Intl.NumberFormat('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
  return path.replace(/C(?:[0-9.]+ ){4}/g,'L').replace(/[0-9]+\.[0-9]+/g,n=>fmt.format(+n));
}
function checkLayers(svg,expected){
  const [defs,...paths]=svg.children;
  const fills=paths.filter(p=>p['data-fill']),edges=paths.filter(p=>p['data-edge']);
  assert.deepEqual(fills.map(p=>p['data-fill']),expected);
  assert.deepEqual(edges.map(p=>p['data-edge']),expected);
  assert.equal(paths.length,expected.length*2);
  for(const [i,key] of expected.entries()){
    const area=fills[i],edge=edges[i];
    assert.equal(area.opacity,'var(--fill-'+key+')');
    const grad=defs.children.find(g=>area.fill==='url(#'+g.id+')');
    assert.equal(grad.gradientUnits,'userSpaceOnUse');
    assert(+grad.y1<+grad.y2);
    assert.deepEqual(grad.children.map(e=>[+e.offset,+e['stop-opacity']]),[[0,1],[1,0]]);
    assert(grad.children.every(e=>e['stop-color']===edge.stroke));
    assert.equal(area['fill-rule'],'evenodd');
    assert.equal(area.stroke,undefined);
    assert.equal(area.d.replace(/V42H[0-9.]+Z/g,''),edge.d);
    assert.equal(edge['stroke-width'],'1');
    assert.equal(edge['vector-effect'],'non-scaling-stroke');
    assert.equal(edge['stroke-linejoin'],'round');
    assert.equal(edge['stroke-linecap'],'round');
    assert.equal(edge.fill,'none');
    assert(!/NaN|Infinity/.test(area.d));
  }
  return {fills,edges};
}
"""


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
        for file in ("smart.py", "monitor.py", "diskio.py", "dashboard.html", "favicon.svg"):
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

    def test_server_uptime(self):
        root = self.fs / "sys"
        boot = 1767225600
        seconds = 26 * 86400 + 8 * 3600 + 36 * 60 + 12
        self.write("proc/uptime", f"{seconds}.99 987654321.50")
        self.write("proc/stat", f"cpu  10 0 0 20 0 0 0 0\ncpu0 10 0 0 20 0 0 0 0\nbtime {boot}\nprocesses 400")
        with patch.object(monitor.time, "time", return_value=boot + seconds + 1):
            for _ in range(2):
                # A new collector must not reset the displayed host uptime.
                data = json.loads(monitor.serialize(monitor.Monitor(root).snapshot()))
                self.assertEqual(data["uptime_seconds"], seconds)
                self.assertEqual(data["boot_time_local"],
                                 time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(boot)))
                self.assertEqual(data["resources"]["cpu"]["logical_cpus"], 1)

    def test_server_uptime_fallbacks(self):
        proc = self.fs / "proc"
        boot = 1767225600
        local = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(boot))
        self.assertEqual(monitor.host_uptime(proc, f"btime {boot}", boot + 62), (62, local))
        self.assertEqual(monitor.host_uptime(proc, "", boot), (None, None))
        for invalid in ("-1", "NaN", "inf", "122x", "1.2.3", " "):
            self.write("proc/uptime", invalid)
            self.assertEqual(monitor.host_uptime(proc, f"btime {boot+1}", boot), (None, None))
        self.write("proc/uptime", "0.09 1.00")
        self.assertEqual(monitor.host_uptime(proc, "", boot), (0, local))
        self.write("proc/uptime", "62.05 500.00")
        self.assertEqual(monitor.host_uptime(proc, "bad", boot + 62), (62, local))

    def test_server_boot_timezone(self):
        script = """
import monitor,sys,time
from pathlib import Path
time.tzset()
print(monitor.host_uptime(Path(sys.argv[1]),'btime 1767225600',1767225610)[1])
"""
        for zone, expected in [("UTC0", "2026-01-01 00:00:00 +0000"),
                               ("CST-8", "2026-01-01 08:00:00 +0800"),
                               ("EST5", "2025-12-31 19:00:00 -0500")]:
            result = subprocess.run([sys.executable, "-B", "-c", script, str(self.fs / "proc")],
                cwd=self.pkg / "usr/lib/minisforum-monitor", env={**os.environ, "TZ":zone},
                text=True, capture_output=True, check=True, timeout=10)
            self.assertEqual(result.stdout.strip(), expected)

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
                              breakdown=None, breakdown_trend=[None],
                              total_trend_bytes=[8 << 30], available_trend_bytes=[6 << 30]))
        for info in ("MemTotal: 1 kB", "MemTotal: 1 kB\nMemAvailable: 2 kB",
                     "MemTotal: 0 kB\nMemAvailable: 0 kB"):
            self.write("proc/meminfo", info)
            self.assertIsNone(m.snapshot()["resources"]["memory"]["percent"])
        self.write("proc/meminfo", "MemTotal: 10 kB\nMemAvailable: 0 kB")
        self.assertEqual(m.snapshot()["resources"]["memory"]["percent"], 100)

    def test_memory_history_in_bytes(self):
        m = monitor.Monitor(self.fs / "sys")
        for i in range(123):
            total = (2**26 if i<60 else 2**27) + 27
            self.write("proc/meminfo",f"MemTotal: {total} kB"+("" if i==8 else f"\nMemAvailable: {7000000+i} kB"))
            self.write("proc/spl/kstat/zfs/arcstats", "" if i<9 or i==42 else f"size 4 {12345678+i}")
            snap = m.snapshot()["resources"]
        mem = snap["memory"]
        for key in ("trend","total_trend_bytes","available_trend_bytes"):
            self.assertEqual(len(mem[key]),120)
        self.assertEqual(len(snap["arc"]["trend"]),120)
        for j in range(120):
            i = j+3
            self.assertEqual(mem["total_trend_bytes"][j], ((2**26 if i<60 else 2**27)+27)*1024)
            self.assertEqual(mem["available_trend_bytes"][j],None if i==8 else (7000000+i)*1024)
            self.assertEqual(snap["arc"]["trend"][j],None if i<9 or i==42 else 12345678+i)
        self.assertEqual(mem["total_trend_bytes"][-1]-mem["available_trend_bytes"][-1],mem["used_bytes"])
        self.assertEqual(mem["trend"][-1],mem["trend"][-2])
        self.assertNotEqual(mem["available_trend_bytes"][-1],mem["available_trend_bytes"][-2])

    def test_memory_composition(self):
        m = monitor.Monitor(self.fs / "sys")
        def sample(free=1024, available=4096, cache=4096, shared=1024, slab=3072):
            self.write("proc/meminfo", f"MemTotal: 16384 kB\nMemFree: {free} kB\n"
                       f"MemAvailable: {available} kB\nCached: {cache} kB\n"
                       f"Shmem: {shared} kB\nBuffers: 512 kB\nSlab: {slab} kB\n"
                       "AnonPages: 6144 kB\nSReclaimable: 1024 kB\nSUnreclaim: 2048 kB\n"
                       "SwapCached: 0 kB\nSwapTotal: 12345 kB\nKReclaimable: 1280 kB")
            return m.snapshot()["resources"]["memory"]
        first = sample()
        expected = dict(anon_bytes=6144*1024, shared_bytes=1024*1024,
                        buffer_cache_bytes=3584*1024, arc_bytes=None,
                        residual_bytes=4608*1024, free_bytes=1024*1024)
        self.assertEqual(first["details"], dict(
            buffers_bytes=512*1024, cache_bytes=3072*1024, slab_reclaimable_bytes=1024*1024,
            slab_unreclaimable_bytes=2048*1024))
        self.assertEqual(first["breakdown"], expected)
        self.assertEqual(sum(v for v in expected.values() if v is not None), first["total_bytes"])
        self.assertEqual(first["percent"],75)
        self.assertEqual(sample(available=12000)["breakdown"],expected)
        self.assertIsNone(sample(cache=0,shared=3000)["breakdown"])
        self.assertIsNone(sample(free=16000)["breakdown"])
        bad=sample(slab=3071)
        self.assertEqual(bad["breakdown"], expected)
        self.assertNotIn("slab_reclaimable_bytes", bad["details"])
        self.assertEqual(sample()["breakdown_trend"],[expected,expected,None,None,expected,expected])
        for free in range(125):
            row = sample(free=free)
            self.assertEqual(sum(v for v in row["breakdown"].values() if v is not None),row["total_bytes"])
        self.assertEqual(len(row["breakdown_trend"]),120)
        self.assertEqual(row["breakdown_trend"][0]["free_bytes"],5*1024)
        self.assertEqual(row["breakdown_trend"][-1],row["breakdown"])

    def memory_files(self, orders=None):
        self.write("proc/meminfo", "MemTotal: 16384 kB\nMemFree: 1024 kB\n"
                   "MemAvailable: 4096 kB\nCached: 4096 kB\nShmem: 1024 kB\n"
                   "AnonPages: 6144 kB\nSlab: 3072 kB\nSUnreclaim: 2048 kB\n"
                   "Buffers: 512 kB\nSReclaimable: 1024 kB\nPageTables: 64 kB\n"
                   "SecPageTables: 32 kB\nVmallocUsed: 320 kB\nKernelStack: 16 kB\n"
                   "Percpu: 123 kB\nKReclaimable: 2048 kB")
        self.write("proc/spl/kstat/zfs/arcstats", "size 4 3145728\nabd_chunk_waste_size 4 4096")
        return self.write("proc/spl/kstat/zfs/abdstats",
                          "scatter_data_size 4 1048576\nscatter_chunk_waste 4 4096\n"
                          "linear_data_size 4 100000\n" + (orders if orders is not None else
                          "scatter_order_0 4 64\nscatter_order_1 4 64\nscatter_order_2 4 16"))

    def test_memory_direct_pages_and_vmalloc(self):
        path = self.memory_files()
        monitor_instance = monitor.Monitor(self.fs / "sys")
        row = monitor_instance.snapshot()["resources"]["memory"]
        self.assertEqual(row["abd_status"], "ok")
        self.assertEqual(row["percent"], 75)
        parts = row["breakdown"]
        self.assertEqual(row["details"]["page_tables_bytes"], 96 << 10)
        self.assertEqual(row["details"]["vmalloc_bytes"], 320 << 10)
        self.assertEqual(row["details"]["abd_bytes"], 1 << 20)
        self.assertEqual(parts, dict(anon_bytes=6144 << 10, shared_bytes=1024 << 10,
                                     buffer_cache_bytes=3584 << 10, arc_bytes=3 << 20,
                                     residual_bytes=1536 << 10, free_bytes=1024 << 10))
        self.assertEqual(sum(parts.values()), row["total_bytes"])
        path.unlink()
        row = monitor_instance.snapshot()["resources"]["memory"]
        self.assertEqual(row["abd_status"], "unavailable")
        self.assertNotIn("abd_bytes", row["details"])
        self.assertEqual(row["breakdown"], parts)
        self.assertEqual(row["breakdown_trend"], [parts, parts])
        path.with_name("arcstats").unlink()
        row = monitor_instance.snapshot()["resources"]["memory"]
        self.assertNotIn("abd_status", row)
        self.assertIsNone(row["breakdown"]["arc_bytes"])
        self.assertEqual(row["breakdown"]["residual_bytes"], 4608 << 10)
        self.assertEqual(row["breakdown_trend"][-2],parts)

    def test_combined_ignores_reference_counters(self):
        self.memory_files()
        m = monitor.Monitor(self.fs / "sys")
        first = m.snapshot()["resources"]["memory"]
        self.write("proc/meminfo", "MemTotal: 16384 kB\nMemFree: 1024 kB\n"
                   "MemAvailable: 4096 kB\nCached: 4096 kB\nShmem: 1024 kB\n"
                   "AnonPages: 6144 kB\nBuffers: 512 kB\nVmallocUsed: 5400 kB")
        new = m.snapshot()["resources"]["memory"]
        self.assertEqual(new["breakdown"], first["breakdown"])
        self.assertEqual(new["details"]["vmalloc_bytes"], 5400 << 10)
        self.assertNotIn("page_tables_bytes", new["details"])

    def test_memory_abd_retry_and_no_stale_data(self):
        path = self.memory_files()
        read = smart.read
        valid = read(path)
        # Same byte sum and padding, but a different allocation distribution.
        changed = valid.replace("_0 4 64", "_0 4 66").replace("_1 4 64", "_1 4 63")
        m = monitor.Monitor(self.fs / "sys")
        for data, status in (([valid, changed, valid, valid], "ok"),
                             ([valid, changed]*3, "changed")):
            reads = []
            def fake(file):
                reads.append(file.name)
                if file.name == "abdstats":
                    return data.pop(0)
                return read(file)
            with patch.object(smart, "read", side_effect=fake):
                memory = m.snapshot()["resources"]["memory"]
            self.assertEqual(data, [])
            self.assertNotIn("vmallocinfo", reads)
            self.assertNotIn("allocinfo", reads)
            self.assertEqual(reads.count("arcstats"), reads.count("meminfo"))
            self.assertEqual(memory["abd_status"], status)
            self.assertEqual(len(memory["breakdown_trend"]), 1 if status=="ok" else 2)
            self.assertEqual(memory["breakdown"]["residual_bytes"], 1536 << 10)
            self.assertEqual(memory["breakdown"]["arc_bytes"], 3 << 20)
            self.assertEqual("abd_bytes" in memory["details"], status=="ok")

    @patch.object(monitor.time, "sleep")
    def test_abd_invalid_fallback(self, sleep):
        m = monitor.Monitor(self.fs / "sys")
        path = self.memory_files()
        original = path.read_text()
        for data in (original+"scatter_order_0 4 64", original+"scatter_order_4 4 0",
                     original.replace("4 1048576", "4 1044480"),
                     original.replace("4 64","4 -1"), original.replace("4 64","2 64"),
                     original.replace("4 64","4 18446744073709551616"),
                     original.replace("_0 4","_00 4"),
                     original.replace("scatter_chunk_waste","missing")):
            path.write_text(data)
            item=m.snapshot()["resources"]["memory"]
            self.assertEqual(item["abd_status"], "invalid")
            self.assertNotIn("abd_bytes", item["details"])
            self.assertEqual(item["breakdown"]["residual_bytes"], 1536 << 10)
        path.write_text(original.replace("4 1048576","4 16777216").replace("_2 4 16","_2 4 976"))
        self.assertEqual(m.snapshot()["resources"]["memory"]["abd_status"],"out_of_range")
        path.write_text(original)
        path.with_name("arcstats").write_text("size 4 1\nabd_chunk_waste_size 4 0")
        self.assertEqual(m.snapshot()["resources"]["memory"]["abd_status"],"invalid")
        path.write_text("scatter_chunk_waste 4 0\nscatter_data_size 4 4096\nscatter_order_0 4 0")
        self.assertEqual(m.snapshot()["resources"]["memory"]["details"]["abd_bytes"],0)

    def test_zfs_arc_breakdown(self):
        m = monitor.Monitor(self.fs / "sys")
        self.write("proc/meminfo", "MemTotal: 67108864 kB\nMemFree: 8388608 kB\n"
                   "MemAvailable: 16777216 kB\nCached: 10485760 kB\nShmem: 2097152 kB\n"
                   "AnonPages: 16777216 kB\nSlab: 3145728 kB\nSUnreclaim: 2097152 kB\n"
                   "Buffers: 1048576 kB\nSReclaimable: 1048576 kB\n")
        name = "proc/spl/kstat/zfs/arcstats"
        header = ("16 1 0x01 135 6480 0 0\nname   type  data\nc 4 100\nc_min 4 20\n"
                  "c_max 4 500\nl2_size 4 100000000000\ncompressed_size 4 900\n")
        def sample():
            return m.snapshot()["resources"]
        original = sample()
        self.assertNotIn("arc",original)
        parts = original["memory"]["breakdown"]
        self.assertIsNone(parts["arc_bytes"])
        self.assertEqual(parts["buffer_cache_bytes"],9 << 30)
        self.assertEqual(parts["residual_bytes"],29 << 30)
        for amount in (12 * 2**30 + 17, 0, parts["residual_bytes"], parts["residual_bytes"]+1, 80*2**30):
            self.write(name, header + f"  size\t 4    {amount}  \ndata_size 4 300\n")
            row = sample()
            delta = parts["residual_bytes"] - amount
            expected = dict(parts,arc_bytes=amount,residual_bytes=delta) if delta>=0 else None
            self.assertEqual(row["memory"]["breakdown"],expected)
            self.assertEqual(row["memory"]["breakdown_trend"][-1],expected)
            self.assertEqual(row["arc"]["counters_bytes"],dict(
                c=100,c_min=20,c_max=500,size=amount,data_size=300))
            self.assertEqual(row["arc"]["trend"][-1],amount)
            self.assertIsNone(row["arc"]["size_minus_eight_parts_bytes"])
            for key in ("percent", "used_bytes", "available_bytes", "total_bytes"):
                self.assertEqual(row["memory"][key], original["memory"][key])
        for bad in ("", "size 4 -1", "size 4 NaN", "size 4 3.0", "size 4",
                    "size 4 12 34", "size 4 10\nsize 4 20", "size 4 " + "9"*5000,
                    "size 4 18446744073709551616", "size 2 55"):
            self.write(name,header+bad)
            row=sample()
            self.assertIsNone(row["arc"]["counters_bytes"].get("size"))
            self.assertEqual(row["memory"]["breakdown"],parts)
        (self.fs / name).unlink()
        self.assertEqual(sample()["arc"]["counters_bytes"],{})
        self.write(name, header + "size 4 4096")
        self.assertEqual(sample()["arc"]["trend"][1],12*2**30+17)
        (self.fs / name).unlink()
        for _ in range(119):
            row=sample()
        self.assertIn("arc",row)
        self.assertNotIn("arc",sample())

    def test_zfs_arc_exact_deltas_and_missing_memory(self):
        m=monitor.Monitor(self.fs/"sys")
        name="proc/spl/kstat/zfs/arcstats"
        # Include a zero L2 header and a non-page-aligned object counter.
        counters=dict(data_size=4096,metadata_size=2048,hdr_size=128,l2_hdr_size=0,
                      dbuf_size=510,dnode_size=512,bonus_size=200,abd_chunk_waste_size=24)
        total=sum(counters.values())
        counters.update(size=total,arc_meta_used=total-4096-24,overhead_size=77,l2_size=8888)
        def sample():
            self.write(name,"".join(f"{k} 4 {v}\n" for k,v in counters.items()))
            r=m.snapshot()["resources"]
            self.assertIsNone(r["memory"]["breakdown"])
            return r["arc"]
        arc=sample()
        self.assertEqual(arc["size_minus_eight_parts_bytes"],0)
        self.assertEqual(arc["size_minus_data_meta_and_waste_bytes"],0)
        counters["size"]-=1
        self.assertEqual(sample()["size_minus_eight_parts_bytes"],-1)
        del counters["l2_hdr_size"]
        self.assertIsNone(sample()["size_minus_eight_parts_bytes"])
        self.assertEqual(sample()["size_minus_data_meta_and_waste_bytes"],-1)

    def test_memory_components_missing(self):
        m = monitor.Monitor(self.fs / "sys")
        self.write("proc/meminfo","MemTotal: 1000 kB\nMemFree: 800 kB\nCached: 80 kB\n"
                   "Shmem: 0 kB\nBuffers: 0 kB\nSReclaimable: 0 kB\n"
                   "AnonPages: 20 kB\nSlab: 0 kB\nSUnreclaim: 0 kB")
        data=m.snapshot()["resources"]["memory"]
        self.assertIsNone(data["percent"])
        self.assertEqual(data["breakdown"]["residual_bytes"],100*1024)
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
        # Generate synthetic addresses from the allowed ranges. Never inspect a host NIC.
        primary, secondary, _ = monitor.LAN_NETWORKS
        ip, unassigned = str(primary[1]), str(primary[2])
        link = dict(ifname="vmbr0", addr_info=[dict(family="inet", local=ip)])
        with patch.object(monitor, "ip_info", side_effect=[[link], [{"dev": "vmbr0"}]]):
            self.assertEqual(monitor.lan_address(), ip)
        with patch.object(monitor, "ip_info", return_value=[link]):
            for value in ("127.0.0.1", "0.0.0.0", "192.0.2.1", unassigned):
                self.assertRaises(ValueError, monitor.lan_address, value)
        link["addr_info"].append(dict(family="inet", local=str(secondary[1])))
        with patch.object(monitor, "ip_info", side_effect=[[link], []]):
            self.assertRaises(ValueError, monitor.lan_address)

    def test_disk_io_live_intervals(self):
        root = self.fs / "sys"
        stat = self.write("sys/block/nvme1n1/stat",
                          "50 1 200 40 20 2 400 90 3 1500 3000 4 5 6 7 8 9")
        self.write("sys/block/nvme1n1/diskseq", "18")
        for name in ("nvme1n1p1", "dm-0", "zd0", "loop0", "sda1"):
            self.write(f"sys/block/{name}/stat", "0 " * 17)
        m = monitor.Monitor(root)
        m.smart = dict(smart_at=42, disks=list(smart.devices(root)), smart_error="")
        self.assertEqual(len(m.smart["disks"]), 1)
        def tick(at):
            with patch.object(diskio.time, "monotonic", return_value=at):
                snapshot = m.snapshot()
                self.assertEqual(snapshot["smart_at"], 42)
                self.assertNotIn("io", m.smart["disks"][0])
                return snapshot["disks"][0]["io"]
        # Monotonic 2.5 s interval, not a hard-coded 5 s. Ignore in-flight,
        # merges, flush, discard and queue time. Rate units are decimal MB/s.
        first = tick(10)
        self.assertEqual(first["trend"]["iops"], [None])
        stat.write_text("150 44 25200 65 70 71 10400 120 0 2125 4209 17 8 9 10 11 12")
        new = tick(12.5)
        self.assertEqual({k: new[k] for k in diskio.FIELDS}, dict(
            read_mbps=5.12, write_mbps=2.048, read_ms=0.25, write_ms=0.6,
            busy_pct=25, iops=60))
        self.assertEqual(new["trend"]["iops"], [None, 60])
        idle = tick(17.5)
        for key in ("read_mbps", "write_mbps", "busy_pct", "iops"):
            self.assertEqual(idle[key], 0)
        self.assertIsNone(idle["read_ms"])
        self.assertIsNone(idle["write_ms"])
        self.assertEqual(new["trend"]["read_ms"], [None, .25])
        stat.write_text("151 44 25208 65 70 71 10400 120 0 7128 4300")
        read = tick(22.5)
        self.assertEqual(read["busy_pct"], 100)
        self.assertEqual(read["read_ms"], 0)
        self.assertIsNone(read["write_ms"])
        self.assertEqual(read["iops"], .2)
        # Broken counters and a reset create gaps, never negative spikes.
        for at, line in ((27.5,"0 "*17),(32.5,"invalid"),(37.5,"0 "*11)):
            stat.write_text(line)
            self.assertTrue(all(v is None for k,v in tick(at).items() if k!="trend"))
        self.assertEqual(tick(42.5)["iops"],0)
        self.write("sys/block/nvme1n1/diskseq", "19")
        # The old SMART scan no longer identifies this device.
        with patch.object(diskio.time, "monotonic", return_value=45):
            self.assertEqual(m.snapshot()["disks"], [])
        m.smart["disks"] = list(smart.devices(root))
        self.assertEqual(tick(47.5)["trend"]["iops"], [None])
        for i in range(121):
            last = tick(52.5 + 5*i)
        self.assertTrue(all(len(curve)==120 for curve in last["trend"].values()))
        stat.unlink()
        self.assertIsNone(tick(662.5)["busy_pct"])
        self.assertEqual(set(diskio.read_groups(root)),{"/dev/nvme1"})

    def test_last_good_io(self):
        self.write("sys/block/nvme0n1/diskseq", "7")
        path = self.write("sys/block/nvme0n1/stat", "0 " * 11)
        app = monitor.Monitor(self.fs / "sys")
        app.smart.update(disks=list(smart.devices(app.root)), smart_at=90)

        def tick(at):
            with patch.object(diskio.time, "monotonic", return_value=at), \
                    patch.object(diskio.time, "time", return_value=at):
                return app.snapshot()["disks"][0]

        first = tick(100)
        self.assertNotIn("last_good", first)
        self.assertNotIn("_block", first)
        path.write_text("20 0 4000 5 10 0 1000 10 0 50 50")
        active = tick(105)
        self.assertNotIn("last_good", active)
        idle = tick(110)
        self.assertEqual(idle["last_good"]["io"], {
            "read_ms": {"at": 105, "value": 0.25},
            "write_ms": {"at": 105, "value": 1.0}})
        self.assertEqual(idle["io"]["iops"], 0)
        self.assertIsNone(idle["io"]["read_ms"])
        self.assertEqual(idle["io"]["trend"]["read_ms"], [None, 0.25, None])
        # Retain zero on a failed sample, without moving the original timestamp.
        path.write_text("missing")
        failed = tick(115)
        self.assertEqual(failed["last_good"]["io"]["iops"], {"value": 0, "at": 110})
        self.assertEqual(failed["last_good"]["io"]["read_ms"]["at"], 105)
        self.assertIsNone(failed["io"]["iops"])
        path.write_text("21 0 4020 5 10 0 1000 10 0 60 60")
        tick(120)
        path.write_text("22 0 4022 5 10 0 1000 10 0 64 64")
        resumed = tick(125)
        self.assertEqual(resumed["io"]["read_ms"], 0)
        self.assertEqual(list(resumed["last_good"]["io"]), ["write_ms"])
        latest = tick(130)
        self.assertEqual(latest["last_good"]["io"]["read_ms"], {"value": 0, "at": 125})
        self.assertEqual(idle["last_good"]["io"]["read_ms"]["value"], 0.25)
        # Last good remains independent of the 120-point trend buffer.
        for i in range(122):
            latest = tick(135 + 5*i)
        self.assertTrue(all(v is None for v in latest["io"]["trend"]["read_ms"]))
        self.assertEqual(latest["last_good"]["io"]["write_ms"], {"value": 1, "at": 105})
        self.assertNotIn("last_good", app.smart["disks"][0])

    def test_latency_at_window_start(self):
        self.write("sys/block/nvme0n1/diskseq", "7")
        path = self.write("sys/block/nvme0n1/stat", "0 " * 11)
        app = monitor.Monitor(self.fs / "sys")
        app.smart.update(disks=list(smart.devices(app.root)), smart_at=90)

        def tick(at):
            with patch.object(diskio.time, "monotonic", return_value=at):
                return app.snapshot()["disks"][0]

        self.assertNotIn("latency_start", tick(100)["io"])
        path.write_text("8 0 800 2 10 0 100 5 0 50 50")
        self.assertNotIn("latency_start", tick(105)["io"])
        # The first displayed gap must retain the value from before the
        # window, not the newer sample which entered later in that window.
        for i in range(120):
            idle = tick(110 + 5*i)
        first = idle["io"]["latency_start"]
        self.assertEqual(first, {"read_ms": .25, "write_ms": .5})
        path.write_text("10 0 820 2 10 0 100 5 0 60 60")
        resumed = tick(710)
        self.assertEqual(resumed["io"]["read_ms"], 0)
        self.assertEqual(resumed["io"]["latency_start"], first)
        self.assertEqual(resumed["io"]["trend"]["read_ms"], [None]*119 + [0])
        self.assertEqual(resumed["last_good"]["io"]["write_ms"]["value"], .5)
        for i in range(120):
            quiet = tick(715 + 5*i)
        self.assertEqual(quiet["io"]["latency_start"], {"read_ms": 0, "write_ms": .5})
        self.assertEqual(quiet["io"]["trend"]["write_ms"], [None]*120)
        self.assertEqual(first, {"read_ms": .25, "write_ms": .5})
        self.write("sys/block/nvme0n1/diskseq", "8")
        app.smart.update(disks=list(smart.devices(app.root)), smart_at=1320)
        new = tick(1320)
        self.assertNotIn("latency_start", new["io"])
        self.assertNotIn("last_good", new)
        self.assertEqual(new["io"]["trend"]["read_ms"], [None])

    def test_partial_smart_failure_and_replacement(self):
        self.write("sys/block/nvme0n1/diskseq", "20")
        self.write("sys/block/nvme0n1/stat", "0 " * 11)
        app = monitor.Monitor(self.fs / "sys")

        def scan(at, **kwargs):
            d, = smart.devices(app.root)
            d.update(**kwargs)
            app.smart.update(smart_at=at, disks=[d])
            return app.snapshot()["disks"][0]

        scan(300, serial="AAA", model="NVMe A", capacity=2000000000000,
             pcie_link="4.0 ×4", temp=37, hours=12, state="ok",
             metrics={"cycles": 4, "hot_minutes": 0})
        row = scan(600, state="error", notes=["读取超时"], metrics={"cycles": 5})
        self.assertEqual(row["state"], "error")
        self.assertEqual(row["notes"], ["读取超时"])
        self.assertIsNone(row["serial"])
        self.assertIsNone(row["temp"])
        self.assertEqual(row["last_good"]["fields"]["serial"], {"at": 300, "value": "AAA"})
        self.assertEqual(row["last_good"]["fields"]["pcie_link"]["value"], "4.0 ×4")
        self.assertEqual(row["last_good"]["metrics"], {"hot_minutes": {"at": 300, "value": 0}})
        row = scan(900, temp=0, serial="AAA", state="crit", metrics={"hot_minutes": None})
        self.assertEqual(row["state"], "crit")
        self.assertNotIn("temp", row["last_good"]["fields"])
        self.assertEqual(row["last_good"]["fields"]["hours"]["at"], 300)
        self.assertEqual(row["last_good"]["metrics"]["cycles"], {"at": 600, "value": 5})
        row = scan(1200, state="idle")
        self.assertEqual(row["last_good"]["fields"]["temp"], {"at": 900, "value": 0})
        row = scan(1500, serial="BBB", state="unknown")
        self.assertNotIn("last_good", row)
        self.assertEqual(row["io"]["trend"]["iops"], [None])
        self.write("sys/block/nvme0n1/diskseq", "21")
        self.assertEqual(app.snapshot()["disks"], [])
        self.assertEqual(app.disk_io.last, {})
        self.assertNotIn("last_good", scan(1800, state="error"))

    def test_previous_values_do_not_cross_disks(self):
        for name in ("sda", "sdb"):
            self.write(f"sys/block/{name}/diskseq", "1" if name=="sda" else "2")
            self.write(f"sys/block/{name}/stat", "0 " * 11)
        app = monitor.Monitor(self.fs / "sys")
        first, second = smart.devices(app.root)
        app.smart.update(smart_at=300, disks=[dict(first, temp=32), dict(second, temp=46)])
        app.snapshot()
        app.smart.update(smart_at=600, disks=[second, first])
        rows = app.snapshot()["disks"]
        self.assertEqual([d["last_good"]["fields"]["temp"]["value"] for d in rows], [46, 32])
        app.smart["disks"] = []
        app.snapshot()
        self.assertEqual(app.disk_io.last, {})

    def test_disk_io_multiple_namespaces(self):
        root = self.fs / "sys"
        a = self.write("sys/block/nvme0n1/stat","0 "*17)
        b = self.write("sys/block/nvme0n2/stat","0 "*17)
        initial = diskio.read_groups(root)["/dev/nvme0"]
        a.write_text("10 0 100 10 0 0 0 0 0 100 120")
        b.write_text("30 0 200 60 30 0 400 75 0 200 210")
        final = diskio.read_groups(root)["/dev/nvme0"]
        result = diskio.interval(initial, final, 5)
        self.assertEqual(result["read_ms"], 1.75)
        self.assertEqual(result["write_ms"], 2.5)
        self.assertEqual(result["read_mbps"], .03072)
        self.assertEqual(result["write_mbps"], .04096)
        self.assertEqual(result["iops"], 14)
        self.assertIsNone(result["busy_pct"])
        self.assertFalse(diskio.interval(initial,final,0))
        b.write_text("0 "*17)
        self.assertEqual(diskio.interval(initial, diskio.read_groups(root)["/dev/nvme0"],5)["busy_pct"],2)
        self.write("sys/block/nvme0n3/stat", "0 "*17)
        self.assertEqual(diskio.interval(initial, diskio.read_groups(root)["/dev/nvme0"],5),{})

    def test_disk_io_multipath(self):
        root = self.fs / "sys"
        sub = "sys/devices/virtual/nvme-subsystem/nvme-subsys6"
        self.write("sys/devices/nvme4/serial","NVME-1")
        self.link(sub+"/nvme4","sys/devices/nvme4")
        self.link("sys/block/nvme6n1/device",sub)
        self.write("sys/block/nvme6n1/stat","0 "*17)
        self.write("sys/block/sda/stat","0 "*17)
        self.assertEqual(set(diskio.read_groups(root)),{"/dev/nvme4","/dev/sda"})
        self.write("sys/devices/nvme5/serial","NVME-2")
        self.link(sub+"/nvme5","sys/devices/nvme5")
        all_paths=diskio.read_groups(root)
        for dev in ("/dev/nvme4","/dev/nvme5"):
            self.assertFalse(diskio.interval(all_paths[dev],all_paths[dev],5))

    def test_hot_minutes(self):
        self.write("block/nvme0n1/size","1")
        for w,c,expected in ((10,2,12),(0,0,0),(None,3,None),(1,None,None),
                             (False,5,None),(-3,3,None),("no",2,None)):
            d, = smart.devices(self.fs)
            nv = {"warning_temp_time":w,"critical_comp_time":c}
            smart.parse(d,{"smart_status":{"passed":True},
                "nvme_smart_health_information_log":nv},0)
            self.assertEqual(d["metrics"]["hot_minutes"],expected)
            self.assertEqual(d["state"],"ok")

    def test_pcie_negotiated(self):
        base="devices/pci0000:00/0000:00:1d.0/0000:03:00.0"
        self.write("devices/pci0000:00/0000:00:1d.0/current_link_speed","8.0 GT/s PCIe")
        self.write(base+"/nvme/nvme2/serial","NVME-X")
        self.link("class/nvme/nvme2",base+"/nvme/nvme2")
        self.write("block/nvme2n1/size","1")
        self.write(base+"/max_link_width","8")
        self.write(base+"/max_link_speed","32.0 GT/s PCIe")
        for speed,lanes,link in [("16.0 GT/s PCIe","4","4.0 ×4"),
                                 ("8 GT/s PCIe","2","3.0 ×2"),
                                 ("2.5 GT/s","1","1.0 ×1"),
                                 ("Unknown","4",None),("8 GT/s","0",None)]:
            self.write(base+"/current_link_speed",speed)
            self.write(base+"/current_link_width",lanes)
            d,=smart.devices(self.fs)
            self.assertEqual(d["pcie_link"],link)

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
                         ["系统信息", "硬盘信息"])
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

    def test_memory_area_layout(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertLess(html.index('id="memoryPercent"'), html.index('id="memoryNumbers"'))
        self.assertNotIn('memoryNote', html)
        self.assertNotIn('已用含 ARC', html)
        self.assertLess(html.index('id="memoryNumbers"'), html.index('id="memoryPlot"'))
        self.assertIn('class="stat-row" id="memoryNumbers"',html)
        self.assertIn('class="reading" id="memoryPlot"',html)
        self.assertIn('#cpuPlot,#memoryPlot{flex:10var(--plot-height);position:relative}',css)
        self.assertNotIn('memory-legend',html)
        self.assertNotIn('memoryBands',html)
        self.assertIn(".stat.total.key:before{background:#000}",css)
        self.assertIn(".stat.available.key:before{background:var(--mem-available-dot)}",css)
        for selector in (":root{", ':root[data-theme="light"]{'):
            theme = css.split(selector,1)[1].split("}",1)[0]
            colors = dict(re.findall(r"--mem-([a-z_-]+):(#[0-9a-f]{6})",theme))
            self.assertEqual(len({colors[k] for k in ("used","arc","available-dot")}),3)
            for k in ("used","arc"):
                self.assertIn(".stat."+k+".key:before{background:var(--mem-"+k+")}",css)

    def test_hover_feedback(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertIn(":is(.summary-panel,.tile,#arcBody,.disk,#coreBody:not(:has(.tile:hover))):hover"
                      "{background:var(--card-hover)}",css)
        self.assertNotIn("--card-edge",css)
        self.assertNotIn(":hover{--line:",css)
        self.assertIn(':root[data-theme="dark"]:is(.summary-panel,#arcBody,.disk):hover>*{--line:',css)
        dark = css.split(":root{",1)[1].split("}",1)[0]
        light = css.split(':root[data-theme="light"]{',1)[1].split("}",1)[0]
        self.assertIn("--card-hover:var(--bg3);",light)
        self.assertIn("--arc-hover:.85;--room-hover:.3;",light)
        self.assertIn("--arc-hover:1;--room-hover:.65;",dark)
        for rule in ("#arcBar.part-fill{opacity:.5}","#arcBar.part:hover.part-fill{opacity:var(--arc-hover)}",
                     "#arcBar.room.part-fill{opacity:0}","#arcBar.room:hover.part-fill{opacity:var(--room-hover)}"):
            self.assertIn(rule,css)

    def test_one_arc_view(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        for key in ("arcSeparate","arcCombined","arcMode","ms03.arcView","arcFallback",
                    "arcPlot","arcPercent","arcFill","arcSize","ARC 独立","ARC 合并","独立显示"):
            self.assertNotIn(key,html)
        self.assertIn('id="arcDetails"',html)
        self.assertIn('id="arcBody"',html)
        self.assertEqual(html.count('class="arc-plot"'),1)

    def test_arc_detail_layout(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertNotIn("八项合计与当前 ARC 一致",html)
        self.assertNotIn('id="arcCheck"',html)
        toggle = html.split('id="arcDetails"',1)[1].split('</button>',1)[0]
        self.assertIn('<small class="expand">查看详情</small>',toggle)
        self.assertIn('<small class="collapse">收起详情</small>',toggle)
        body = html.split('id="arcBody" hidden>',1)[1].split('id="resources"',1)[0]
        self.assertIn('<h3>ZFS ARC 详情</h3>',body)
        names = re.findall('id="(arc[A-Z][a-z]+)"', body)
        self.assertEqual(names,["arcParts","arcRatio","arcLimits","arcBar","arcAccounting","arcHeadroom"])
        self.assertIn('id="arcBar" class="arc-plot"',body)
        self.assertIn('#arcBar.part-fill{opacity:.5}',css)
        self.assertIn('#arcBar.room.part-fill{opacity:0}',css)
        self.assertIn('.arc-layout{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))',css)
        self.assertIn('.arc-legend{display:grid;grid-template-columns:repeat(4,minmax(0,1fr))',css)
        self.assertIn('.arc-layout{grid-template-columns:minmax(0,1fr)',css.split('@media(max-width:879px){')[1])
        self.assertIn('.arc-legend{grid-template-columns:repeat(2,minmax(0,1fr))',css.split('@media(max-width:540px){')[1])
        for root in (":root{",':root[data-theme="light"]{'):
            palette = dict(re.findall(r"--([\w-]+):(#[0-9a-f]{6})",css.split(root)[1].split("}")[0]))
            tokens = ['mem-arc','mem-used','mem-buffer_cache','arc-l2','mem-available',
                      'arc-dnode','arc-bonus','arc-waste','mem-available-dot']
            self.assertEqual(len(set(palette[key] for key in tokens)),9)

    @unittest.skipUnless(shutil.which("node"), "Node.js exercises the packaged dashboard")
    def test_arc_detail_values_and_limits(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();",1)[0]
        checks = r"""
const assert=require('node:assert/strict');
class Element {
  constructor(){this.children=[];this.style={setProperty(k,v){this[k]=v}}}
  setAttribute(k,v){this[k]=v}
  getAttribute(k){return this[k]??null}
  append(e){this.children.push(e)}
  replaceChildren(){this.children=[]}
}
const nodes={},document={getElementById:id=>nodes[id]??=new Element(),
  createElement:()=>new Element(),createElementNS:()=>new Element()};
const GiB=2**30,MiB=2**20;
const sample={size:16*GiB,c_min:GiB,c:24*GiB,c_max:48*GiB,
  data_size:10*GiB,metadata_size:2*GiB,hdr_size:256*MiB,l2_hdr_size:0,
  dbuf_size:GiB,dnode_size:GiB,bonus_size:768*MiB,abd_chunk_waste_size:GiB};
function draw(mods={}){
  arcPanel({counters_bytes:{...sample,...mods}},{},128*GiB);
  assert.equal(by('arcBar').children.length,1);
  return by('arcBar').children[0];
}
const labels=id=>by(id).children.map(n=>n.children[0].textContent);
const readings=id=>by(id).children.map(n=>n.children[1].children.map(x=>x.textContent).join(' '));
const first=draw();
assert.deepEqual(labels('arcParts'),['数据缓存','元数据缓存','ARC 头部','L2ARC 头部','Dbuf','Dnode','Bonus 缓冲','ABD 对齐损耗']);
assert.deepEqual(readings('arcParts'),['10.000 GB','2.000 GB','256.00 MB','0 B','1.000 GB','1.000 GB','768.00 MB','1.000 GB']);
assert.deepEqual(labels('arcLimits'),['当前','下限','目标','上限']);
assert.deepEqual(readings('arcLimits'),['16.000 GB','1.000 GB','24.000 GB','48.000 GB']);
assert.equal(by('arcTargets').textContent,'ZFS ARC · 占总内存 12.50%');
assert.equal(by('arcRatio').textContent,'占上限 33.33%');
assert.equal(by('arcHeadroom').textContent,'距上限 32.000 GB');
assert.equal(first.children.length,8);
assert.equal(first.role,'img');
assert.ok(first['aria-label'].includes('L2ARC 头部：0B，占比0.00%'));
const colors=by('arcParts').children.map(n=>n.style['--dot']);
assert.equal(new Set(colors).size,8);
const parts=[0,1,2,4,5,6,7];
let cursor=0;
for(const [i,g] of first.children.entries()){
  assert.equal(g.children.length,1);
  const [seg]=g.children;
  const {description}=arcSegments.get(seg);
  const bytes=i<parts.length?sample[arcFields[parts[i]][0]]:32*GiB;
  assert.equal(seg.fill,i<parts.length?colors[parts[i]]:'var(--mem-available-dot)');
  assert.equal(+seg.width,100*bytes/sample.c_max);
  assert.equal(+seg.x,cursor);
  assert.equal(seg.stroke,undefined);
  assert.equal(seg.class,'part-fill');
  assert.equal(g.class,i<parts.length?'part':'room');
  assert.equal(seg['pointer-events'],'all');
  assert.ok(first['aria-label'].includes(description));
  if(i<parts.length){
    assert.equal(description,by('arcParts').children[parts[i]]['aria-description']);
    assert.ok(description.endsWith('，占比'+(100*bytes/sample.size).toFixed(2)+'%'));
  }else assert.equal(description,'距上限：32.000GB');
  cursor+=+seg.width;
}
assert.equal(arcSegments.get(first.children[0].children[0]).description,'数据缓存：10.000GB，占比62.50%');
assert.ok(Math.abs(cursor-100)<1e-10);
assert.equal(draw({c:8*GiB,c_min:null}).children.length,8);
assert.equal(readings('arcLimits')[1],'—');
assert.equal(draw({l2_hdr_size:1,size:16*GiB+1}).children.length,9);
assert.equal(draw({c_max:16*GiB}).children.length,7);
assert.equal(by('arcHeadroom').textContent,'距上限 0 B');
assert.equal(by('arcRatio').textContent,'占上限 100.00%');
const zero=draw({...Object.fromEntries(arcFields.map(([k])=>[k,0])),size:0});
assert.equal(zero.children.length,1);
assert.equal(zero.children[0].children[0].fill,'var(--mem-available-dot)');
assert(!zero['aria-label'].includes('占比'));
assert.equal(+zero.children[0].children[0].width,100);
assert.equal(by('arcRatio').textContent,'占上限 0.00%');
for(const n of [null,undefined,-1,0,Number.MAX_SAFE_INTEGER+1]){
  assert.match(draw({c_max:n}).textContent,/上限暂不可用/);
  assert.equal(by('arcHeadroom').textContent,'距上限 —');
  assert.equal(by('arcRatio').textContent,'占上限 —');
}
assert.match(draw({c_max:8*GiB}).textContent,/超过上限/);
assert.equal(by('arcHeadroom').textContent,'超出上限 8.000 GB');
assert.match(draw({size:null}).textContent,/当前 ARC 暂不可用/);
assert.match(draw({hdr_size:null}).textContent,/分项暂不完整/);
assert.equal(readings('arcParts')[2],'—');
for(const delta of [-1,1])assert.match(draw({size:sample.size+delta}).textContent,/分项与当前值不符/);
assert.equal(draw().children.length,8);
assert.equal(by('arcHeadroom').textContent,'距上限 32.000 GB');
"""
        subprocess.run(["node","-"],input=script+checks,text=True,check=True,timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node.js exercises the shared tooltip")
    def test_arc_segment_hover(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();",1)[0]
        checks = r"""
const assert=require('node:assert/strict');
class El {
  constructor(tag){this.tag=tag;this.children=[];this.style={setProperty(k,v){this[k]=v}};this.events={}}
  setAttribute(k,v){this[k]=v}
  getAttribute(k){return this[k]??null}
  append(el){this.children.push(el)}
  replaceChildren(){this.children=[]}
  getBoundingClientRect(){return this.rect}
  addEventListener(k,fn){this.events[k]=fn}
}
const window=new El(),document=new El(),nodes={};
let hit;
document.documentElement={clientWidth:320,clientHeight:260};
document.elementFromPoint=()=>hit;
document.getElementById=k=>nodes[k]??=new El();
document.createElement=t=>new El(t);
document.createElementNS=(ns,t)=>new El(t);
const guide=by('trendHover'),tip=by('trendTip');
tip.offsetWidth=208;tip.offsetHeight=29;
const GiB=2**30;
function draw(n){
  arcChart({...Object.fromEntries(arcFields.map(([k])=>[k,0])),
    data_size:n*GiB,metadata_size:(16-n)*GiB,size:16*GiB,c_max:48*GiB});
  return by('arcBar').children[0].children.map(g=>{
    assert.deepEqual(g.children.map(el=>el.tag),['rect']);
    const segment=g.children[0];
    const left=10+3*segment.x,width=3*segment.width;
    segment.rect={left,right:left+width,top:100,bottom:172,width,height:72};
    return segment;
  });
}
function move(node,x,y=125,pointerType='mouse'){
  hit=node;
  document.events.pointermove({target:hit,clientX:x,clientY:y,pointerType});
}
watchTrends();
const [data,meta,room]=draw(10);
for(const id of trendDots)by(id).hidden=false;
move(data,12);
assert.equal(guide.hidden,false);
assert.equal(guide.style.height,'0px');
assert.ok(trendDots.every(id=>by(id).hidden));
assert.equal(tipText(tip),'数据缓存：10.000GB，占比62.50%');
assert.equal(parseFloat(tip.style.left)+12,8);
assert.equal(parseFloat(tip.style.top)+tip.offsetHeight,-12);
const oldCell=tip.children[2];
move(data,40);
assert.equal(tip.children[2],oldCell);
move(meta,82);
assert.equal(tipText(tip),'元数据缓存：6.000GB，占比37.50%');
move(room,308);
assert.equal(tipText(tip),'距上限：32.000GB');
assert.equal(parseFloat(tip.style.left)+308+tip.offsetWidth,312);
move(data,24);
hit=draw(8)[0];restoreTrend();
assert.equal(tipText(tip),'数据缓存：8.000GB，占比50.00%');
hit.rect.top=10;hit.rect.bottom=82;move(hit,24,20);
assert.equal(parseFloat(tip.style.top),84);
document.events.keydown({key:'Escape'});assert(guide.hidden);
move(hit,24,20,'touch');assert(guide.hidden);
move(hit,24,20);document.events.pointerleave();assert(guide.hidden);
move(hit,24,20);by('arcDetails').events.click();assert(guide.hidden);
move(hit,24,20);hit=null;restoreTrend();assert(guide.hidden);
"""
        subprocess.run(["node","-"],input=script+TIP_CHECKS+checks,text=True,check=True,timeout=10)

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
        keys = ("cpu", "frequency", "package", "fan", "coreFrequency", "temperature",
                "acpi", "ssd", "used", "arc")
        for root, values in [(":root{", (.24,.22,.23,.23,.19,.23,.24,.24,.24,.24)),
                             (':root[data-theme="light"]{', (.20,.19,.20,.20,.17,.21,.20,.20,.20,.20))]:
            theme = css.split(root,1)[1].split("}",1)[0]
            for key, value in zip(keys, values):
                self.assertAlmostEqual(float(theme.split("--fill-"+key+":",1)[1].split(";",1)[0]),value)
            colors = dict(re.findall(r"--([a-z0-9_-]+):(#[0-9a-f]{6})",theme))
            self.assertEqual(colors["peach"], colors["cpu-temperature"])
            self.assertEqual(colors["mint"], colors["cpu-fan"])

    def test_cpu_plot_background(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        dark = css.split(":root{",1)[1].split("}",1)[0]
        light = css.split(':root[data-theme="light"]{',1)[1].split("}",1)[0]
        self.assertIn("--cpu-bg:#273950;",dark)
        self.assertIn("--cpu-bg:#f3f7fc;",light)
        self.assertIn("background:var(--cpu-bg)",css.split(".arc-plot{",1)[1].split("}",1)[0])
        self.assertIn("#cpuPlotsvg,#memoryPlotsvg{position:absolute;inset:0}",css)
        self.assertIn("background:var(--cpu-bg)",css.split(".overview.reading{",1)[1].split("}",1)[0])
        self.assertIn('.overview.readingsvg{height:100%;background:transparent;margin:0}',css)

    def test_square_charts_and_rounded_cards(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertNotIn("--plot-radius", css)
        for selector in (".overview.reading{", ".readingsvg{display:block;", ".arc-plot{"):
            rule = css.split(selector, 1)[1].split("}", 1)[0]
            self.assertIn("border-radius:0;", rule)
            self.assertIn("overflow:hidden", rule)
        for selector, rule in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            if any(key in selector for key in (".reading", ".arc-plot", "#memoryPlot")):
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
        self.assertIn('button.summary-foot[aria-expanded="true"].expand,button.summary-foot[aria-expanded="false"].collapse{display:none}',css)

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
        self.assertIn("background-color:var(--cpu-bg);", plot)
        for prop in ("box-shadow:", "background-image:", "gradient("):
            self.assertNotIn(prop, plot)
        self.assertNotIn("--plot-tint", css)
        self.assertIn("shape-rendering:geometricPrecision",css)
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
  getAttribute(k){return this[k]??null}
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
  assert.ok(expected.startsWith('M0.0000 '));
  assert.equal(cpuEdge([null,...v]),expected);
  assert.equal(cpuEdge([null,null,...v]),expected);
}
assert.equal(knots(cpuEdge([null,0,25,null,50,25,null])),'M0.00 42.00L28.00 31.50M84.00 21.00L112.00 31.50');
const svg=render([0,50,100],[0,2350,4700],[0,50,100],[0,4000,8000]);
const {fills,edges}=checkLayers(svg,['frequency','fan','cpu','package']);
assert.deepEqual(edges.map(p=>p.stroke),['var(--cpu-frequency)','var(--cpu-fan)','var(--cpu-usage)','var(--cpu-temperature)']);
assert.equal(svg.children.at(-2),fills[3]);
assert.equal(svg.children.at(-1),edges[3]);
const fade=[[.43,.62,.09],[.23,.39,.14],[.025,.03,.06],[.39,.42,.52]];
for(const [i,area] of fills.entries()){
  const mask=svg.children[0].children.find(e=>area.mask==='url(#'+e.id+')');
  assert.deepEqual(mask.children.slice(1).map(p=>Number(p.opacity)),fade[i].map(v=>v*.36));
  assert.equal(mask.maskUnits,'userSpaceOnUse');
  assert.equal(mask.children[0].fill,'white');
  assert.equal(knots(area.d),'M0.00 42.00L70.00 21.00L140.00 0.00V42H0.00Z');
}
// The path may soften jitter, but the hover source, endpoints and range stay intact.
const noisy=Object.freeze([4,24,8,25,11,78,50,23,48,35,4]);
const filtered=trendData.get(render(noisy))[0];
assert.deepEqual(filtered.history,noisy);
assert(Math.abs(Math.min(...filtered.heights)-(1-.78))<1e-10);
assert(Math.abs(filtered.heights.at(-1)-(1-.04))<1e-10);
assert.notEqual(filtered.heights[1],1-.24);
const cubic=filtered.runs[0].d.split('C');
assert.equal(cubic.length,noisy.length);
let y=Number(cubic[0].split(' ')[1]);
for(const segment of cubic.slice(1)){
  const [,a,,b,,end]=segment.split(' ').map(Number);
  for(const control of [a,b])assert(control>=Math.min(y,end)&&control<=Math.max(y,end));
  y=end;
}
const halves=render([...noisy,null,...noisy]);
assert.equal(trendData.get(halves)[0].runs.length,2);
assert.deepEqual(trendData.get(halves)[0].heights.slice(0,noisy.length),filtered.heights);
const mixed=render([null,30,40,50],[1700,2700,3700,4700],[40,52],[2200]);
const data=trendData.get(mixed);
assert.deepEqual(data.map(s=>s.history),[[30,40,50],[2.7,3.7,4.7],[null,40,52],[null,null,2200]]);
assert.equal(knots(trendData.get(mixed)[2].runs.map(run=>run.d).join('')),'M70.00 25.20L140.00 20.16');
assert.equal(knots(trendData.get(mixed)[0].runs.map(run=>run.d).join('')),'M0.00 29.40L70.00 25.20L140.00 21.00');
// Zero is a valid usage value, including the first measured interval.
for(let n=3;n<=120;n++){
  const ticks=Array.from({length:n},(_,i)=>i);
  const warming=[null,...ticks.slice(0,-1)];
  const initial=render(warming,ticks.map(i=>i*10),ticks,ticks.map(i=>1000+i));
  const lines=initial.children.filter(p=>p['data-edge']);
  assert(lines.every(line=>line.d.startsWith('M0.0000 ')));
  assert.deepEqual(trendData.get(initial).map(s=>s.history.length),Array(4).fill(n-1));
  assert.deepEqual(trendData.get(initial).map(s=>s.history[0]),[0,.01,1,1001]);
  assert.deepEqual(trendData.get(initial).map(s=>s.history.at(-1)),[n-2,(n-1)/100,n-1,n+999]);
}
const gap=render([null,20,null,30],[1100,1200,1300,1400],[30,31,32,33],[12,13,14,15]);
assert.deepEqual(trendData.get(gap).map(s=>s.history),[[20,null,30],[1.2,1.3,1.4],[31,32,33],[13,14,15]]);
assert.equal(knots(trendData.get(gap)[0].runs.map(run=>run.d).join('')),'M0.00 33.60M140.00 29.40');
for(const noCpu of [[],[null,null,null],[null,null,5],[8,9]]){
  const available=render(noCpu,[2000,2100,2200]);
  assert.deepEqual(trendData.get(available)[1].history,[2,2.1,2.2]);
}
const above=render([100,125],[1175,5100],[-5,110],[0,8300]);
assert.deepEqual(trendData.get(above).map(item=>item.heights),[[0,0],[.75,0],[1,0],[1,0]]);
const alone=render([],[1175,1175]);
assert.equal(knots(trendData.get(alone)[1].runs.map(run=>run.d).join('')),'M0.00 31.50L140.00 31.50');
checkLayers(alone,['frequency']);
assert.equal(alone.children[1].mask,undefined);
assert.equal(trendData.get(alone)[2].runs.map(run=>run.d).join(''),'');
"""
        subprocess.run(["node", "-"], input=script+PLOT_CHECKS+checks, text=True, check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node.js exercises text and plot tooltips")
    def test_plain_text_hints(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = html.split("#trendTip.note{",1)[1].split("}",1)[0]
        for rule in ("display:block","white-space:pre-wrap","text-align:left","overflow-wrap:anywhere"):
            self.assertIn(rule,css)
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();",1)[0]
        checks = r"""
const assert=require('node:assert/strict');
const document={createElement(){throw Error('An ordinary hint must not generate grid cells')}};
const tip={};
for(const text of [
  '已用：78,565,689,263 B\n总计减去可用，包含图中蓝色的 ZFS ARC',
  '开机时间：2026-12-24 08:15:00 +0800（服务器本地时间）',
  '当前 ARC：1,073,741,824 B\n总内存：8,589,934,592 B',
  '写入延迟：量程 0–1 ms\n缺测时沿用上次有效延迟\n上次有效读数：2026/12/24 12:00:30',
  '<model>  '+ 'A'.repeat(280), '/sys/devices/'+'0000:00:01.0/'.repeat(12)
]){
  tip.className='multi';
  makeTextTip(tip,text);
  assert.equal(tip.className,'note');
  assert.equal(tip.textContent,text);
}
"""
        subprocess.run(["node","-"],input=script+checks,text=True,check=True,timeout=10)

    def test_hover_grid(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = html.split("<style>")[1].split("</style>")[0]
        grid = css.split("#trendTip.multi{", 1)[1].split("}", 1)[0]
        self.assertIn("display:grid", grid)
        self.assertIn("grid-template-columns:max-content 1em minmax(0,max-content)", grid)
        self.assertIn("align-items:baseline", grid)
        name = css.split("#trendTip .tip-name{", 1)[1].split("}", 1)[0]
        self.assertIn("justify-content:space-between", name)
        self.assertNotIn("margin-inline-start:auto", css.split("#trendTip.multi{", 1)[1].split(".unit{", 1)[0])
        self.assertIn("#trendTip .tip-colon{text-align:center}", css)
        self.assertIn("text-align:left", css.split("#trendTip .tip-value{", 1)[1].split("}", 1)[0])

    @unittest.skipUnless(shutil.which("node"), "Node.js exercises the packaged dashboard")
    def test_hover_readings(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();", 1)[0]
        checks = r"""
const assert=require('node:assert/strict');
class Element {
  constructor(){this.children=[];this.style={setProperty(k,v){this[k]=v}};this.events={}}
  setAttribute(k,v){this[k]=v}
  getAttribute(k){return this[k]??null}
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
  memory:{trend:[20,67.4,90],percent:90,total_bytes:100*2**30,available_bytes:10*2**30,
          total_trend_bytes:[100,100,100].map(n=>n*2**30),available_trend_bytes:[80,32,10].map(n=>n*2**30)}};
dashboard(data,[fan,ssd,temp]);
const cpu=summary();
move(cpu,10);
assert.equal(guide.hidden,false);
assert.equal(dot.hidden,false);
assert.equal(dot.style.top,'56px');
assert.equal(guide.style.left,'10px');
assert.equal(parseFloat(tip.style.left)+10,8);
assert.equal(tipText(tip),'占用：0.0%\n频率：1.00 GHz\n温度：-5 °C\n风扇：0 RPM');
const firstCells=tip.children.slice();
move(cpu,160);
assert.ok(firstCells.every((cell,index)=>cell===tip.children[index]));
assert.equal(guide.style.left,'160px');
assert.equal(dot.hidden,false);
assert.equal(dot.style.top,'42px');
assert.equal(dot.style.color,'var(--cpu-usage)');
assert.equal(tipText(tip),'占用：25.0%\n频率：2.35 GHz\n温度：50 °C\n风扇：'+number(4000,' RPM'));
for(const [id,color] of [['frequencyDot','var(--cpu-frequency)'],['packageDot','var(--cpu-temperature)'],['fanDot','var(--cpu-fan)']]){
  assert.equal(by(id).hidden,false);
  assert.equal(by(id).style.top,'28px');
  assert.equal(by(id).style.color,color);
}
move(cpu,310);
for(const id of ['trendDot','frequencyDot','packageDot','fanDot'])assert.equal(by(id).style.top,'0px');
assert.equal(tipText(tip),'占用：100.0%\n频率：5.10 GHz\n温度：107.5 °C\n风扇：'+number(8200,' RPM'));
assert.equal(parseFloat(tip.style.left)+310+tip.offsetWidth,312);
move(by('memoryPlot').children[0],160);
assert.notEqual(tip.children[0],firstCells[0]);
assert.equal(tipText(tip),'总计：100.00 GB\n已用：68.00 GB\nZFS：无数据\n可用：32.00 GB');
assert.equal(dot.hidden,true);
assert.ok(Math.abs(parseFloat(by('frequencyDot').style.top)-56*.32)<1e-6);
for(const id of ['packageDot','fanDot'])assert.equal(by(id).hidden,true);
move(chart('resources',1),160);
assert.equal(tipText(tip),number(2510,' RPM'));
assert.equal(tip.children.length,1);
assert.ok(Math.abs(parseFloat(dot.style.top)-56*(1-2510/8000))<1e-6);
dashboard({cpu:{trend:[null,12,null,24]},frequency:{trend:[1000,1800,2100,2400]}},[]);
move(summary(),160);
assert.equal(dot.hidden,true);
assert.ok(tipText(tip).startsWith('占用：无数据\n频率：2.10 GHz'));
dashboard({cpu:{percent:0,trend:[0,33.3,66]}},[]);
move(cpu,160);
target=summary();target.rect=rect;
restoreTrend();
assert.ok(tipText(tip).startsWith('占用：33.3%'));
assert.ok(tipText(tip).endsWith('风扇：无数据'));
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
const coreLayers=checkLayers(overlay,['coreFrequency','temperature']);
assert.deepEqual(coreLayers.edges.map(e=>e.stroke),['var(--core-freq)',ink.pink]);
assert.equal(overlay.children.at(-2),coreLayers.fills[1]);
assert.equal(overlay.children.at(-1),coreLayers.edges[1]);
assert.equal(knots(coreLayers.fills[0].d),'M0.00 21.00L46.67 0.00V42H0.00ZM140.00 0.00V42H140.00Z');
assert.equal(knots(coreLayers.edges[0].d),'M0.00 21.00L46.67 0.00M140.00 0.00');
assert.deepEqual(trendData.get(overlay)[1].history,[2.35,4.7,null,4.9]);
for(const [x,t,missing,speedY] of [[10,'温度：42 °C\n频率：2.35 GHz',false,28],
    [110,'温度：无数据\n频率：4.70 GHz',true,0],[210,'温度：50 °C\n频率：无数据',false,null],
    [310,'温度：52 °C\n频率：4.90 GHz',false,0]]){
  move(overlay,x);assert.equal(tipText(tip),t);assert.equal(dot.hidden,missing);
  assert.equal(speedDot.hidden,speedY===null);
  if(speedY!==null)assert.equal(speedDot.style.top,speedY+'px');
}
// At full clock speed the frequency marker is on the top edge of the chart.
assert.equal(parseFloat(tip.style.top)+tip.offsetHeight,-12);
move(overlay,310,30,{...rect,top:10,bottom:66});
assert.ok(parseFloat(tip.style.top)>=parseFloat(dot.style.top)+12);
move(overlay,110,30,{...rect,top:10,bottom:66});
assert.equal(parseFloat(tip.style.top),12);
move(chart('resources',1),160);
assert.equal(speedDot.hidden,true);
dashboard({},[{...core,trend:[null,null],freq_trend_mhz:[1000,1400]}]);
move(chart('temps'),310);
assert.equal(tipText(tip),'温度：无数据\n频率：1.40 GHz');
dashboard({},[{...core,freq_mhz:null,freq_trend_mhz:[null,null,null,null]}]);
move(chart('temps'),310);
assert.equal(tipText(tip),'温度：52 °C\n频率：无数据');
assert.equal(by('temps').children[0].children[1].children[0].children[2].textContent,'—');
dashboard({},[temp]);assert.equal(by('coreLegend').hidden,true);
const MiB=2**20,total=1000*MiB;
const details={slab_reclaimable_bytes:50*MiB,slab_unreclaimable_bytes:20*MiB,
    abd_bytes:10*MiB,vmalloc_bytes:5*MiB,page_tables_bytes:5*MiB};
const memory={total_bytes:total,used_bytes:580*MiB,available_bytes:420*MiB,details,
    total_trend_bytes:[total,total,total],available_trend_bytes:[500*MiB,400*MiB,420*MiB]};
const arc={counters_bytes:{size:80*MiB,c:100*MiB,c_min:10*MiB,c_max:200*MiB,abd_chunk_waste_size:MiB},
    trend:[100*MiB,200*MiB,80*MiB]};
const memoryBox=by('memoryPlot'), legend=by('memoryNumbers');
const legendText=()=>legend.children.map(e=>e.children[0].textContent);
const values=()=>legend.children.map(e=>e.children[1].children.map(k=>k.textContent).join(' '));
const chartMem=()=>memoryBox.children[0];
const bands=()=>chartMem().children.filter(p=>p['data-fill']);
dashboard({memory,arc},[]);
assert.deepEqual(legendText(),['总计','已用','ZFS ARC','可用']);
assert.deepEqual(values(),['1000.00 MB','580.00 MB','80.00 MB','420.00 MB']);
assert.match(legend.children[1]['aria-description'],/包含.*ZFS ARC/);
assert.match(legend.children[2]['aria-description'],/83,886,080 B/);
assert.match(legend.children[3]['aria-description'],/MemAvailable/);
assert.equal(by('memoryPercent').textContent,'占用率 58.00%');
assert.equal(chartMem().viewBox,'0 0 140 42');
assert.equal(chartMem().role,'img');
const memoryLayers=checkLayers(chartMem(),['used','arc']);
assert.deepEqual(memoryLayers.edges.map(e=>e.stroke),['var(--mem-used)','var(--mem-arc)']);
const edge='M0.00 21.00L70.00 16.80L140.00 17.64';
assert.equal(knots(bands()[0].d),edge+'V42H0.00Z');
assert.equal(knots(bands()[1].d),'M0.00 37.80L70.00 33.60L140.00 38.64V42H0.00Z');
move(chartMem(),160);
assert.equal(tipText(tip),'总计：1000.00 MB\n已用：600.00 MB\nZFS：200.00 MB\n可用：400.00 MB');
assert.deepEqual(legendText(),['总计','已用','ZFS ARC','可用']);
assert.equal(by('trendDot').hidden,true);
assert.ok(Math.abs(parseFloat(by('frequencyDot').style.top)-56*.4)<1e-6);
assert.ok(Math.abs(parseFloat(by('packageDot').style.top)-56*.8)<1e-6);
assert.equal(by('fanDot').hidden,true);
assert.deepEqual(capacity(2**30),{value:'1.00',unit:'GB'});
assert.deepEqual(capacity(0),{value:'0',unit:'B'});
assert.deepEqual(capacity(3*2**30+2**28,true),{value:'3.25',unit:'GB'});
assert.equal(by('arcPanel').hidden,false);
assert.equal(by('arcTargets').textContent,'ZFS ARC · 占总内存 8.00%');
by('arcDetails').events.click();
assert.equal(by('arcBody').hidden,false);
assert.match(by('arcAccounting').textContent,/可回收 Slab 50 MB/);
assert.match(by('arcAccounting').textContent,/10\.000%/);
assert.match(by('arcAccounting').textContent,/ZFS ABD 10 MB/);
memoryPanel(memory,{counters_bytes:{}});
assert.equal(by('arcBody').hidden,false);
assert.equal(values()[2],'—');
assert.equal(by('arcTargets').textContent,'ZFS ARC · 占比暂不可用');
assert.doesNotMatch(by('arcAccounting').textContent,/10\.000%/);
checkLayers(chartMem(),['used']);
assert.equal(knots(bands()[0].d),edge+'V42H0.00Z');
memoryPanel(memory,{counters_bytes:{size:0},trend:[0,0,0]});
assert.equal(values()[2],'0 B');
assert.equal(by('arcTargets').textContent,'ZFS ARC · 占总内存 0.00%');
assert.deepEqual(trendData.get(chartMem())[2].history,[0,0,0]);
memoryPanel(memory,{counters_bytes:{size:700*MiB},trend:[null,620*MiB,700*MiB]});
assert.equal(by('memoryPercent').textContent,'占用率 58.00%');
assert.equal(values()[1],'580.00 MB');
assert.equal(values()[2],'700.00 MB');
assert.match(by('arcTargets').textContent,/本次不绘制 ARC 曲线/);
checkLayers(chartMem(),['used']);
assert.equal(knots(bands()[0].d),edge+'V42H0.00Z');
memoryPanel({...memory,total_trend_bytes:[total,total,total,total,total],
    available_trend_bytes:[0,0,null,200*MiB,420*MiB]},arc);
assert.deepEqual(trendData.get(chartMem())[2].history,[null,null,100*MiB,200*MiB,80*MiB]);
assert.equal(knots(bands()[0].d),'M0.00 0.00L35.00 0.00V42H0.00ZM105.00 8.40L140.00 17.64V42H105.00Z');
assert.equal(knots(bands()[1].d),'M105.00 33.60L140.00 38.64V42H105.00Z');
move(chartMem(),160);
assert.equal(tipText(tip),'总计：1000.00 MB\n已用：无数据\nZFS：100.00 MB\n可用：无数据');
assert.equal(by('packageDot').hidden,true);
memoryPanel({...memory,total_trend_bytes:[total],available_trend_bytes:[420*MiB]},arc);
assert.equal(chartMem().textContent,'等待下一次采样');
memoryPanel({total_bytes:total,available_bytes:total,total_trend_bytes:[total,total],available_trend_bytes:[0,total]});
assert.deepEqual(values(),['1000.00 MB','0 B','—','1000.00 MB']);
assert.equal(knots(bands()[0].d),'M0.00 0.00L140.00 42.00V42H0.00Z');
assert.equal(by('arcBody').hidden,true);
assert.equal(by('arcPanel').hidden,true);
for(const invalid of [null,undefined,total+1,-1,Infinity]){
  assert.equal(memoryPoint(total,invalid,null).bytes.used,null);
}
const GiB=2**30;
for(let i=0;i<500;i++){
  const t=94*GiB-3072*i,a=20*GiB+11003*i;
  const p=memoryPoint(t,a,17*GiB+i);
  assert.equal(p.bytes.used+p.bytes.available,t);
  const cents=k=>Math.round(Number(p.display[k].value)*100);
  assert.equal(cents('used')+cents('available'),cents('total'));
}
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
  assert.equal(tipText(tip).split('\n')[0],'占用：'+all[i].toFixed(1)+'%');
}
"""
        subprocess.run(["node", "-"], input=script+PLOT_CHECKS+TIP_CHECKS+checks, text=True, check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node.js checks disk charts")
    def test_live_disk_dashboard(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = html.split("<style>")[1].split("</style>")[0]
        name_css = css.split(".disk .disk-id strong{", 1)[1].split("}")[0]
        for rule in ("white-space:nowrap","overflow:hidden","text-overflow:ellipsis"):
            self.assertIn(rule, name_css)
        self.assertNotIn("line-clamp", name_css)
        self.assertIn("clamp(var(--id-min),var(--model-width,0px),var(--id-max)) repeat(2,minmax(0,1fr))",css)
        self.assertIn("--id-max:calc(100% - 2 * (var(--disk-gap) + var(--io-min)))",css)
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();", 1)[0]
        checks = r"""
const assert=require('node:assert/strict');
class E {
  constructor(tag){
    this.tag=tag;this.dataset={};this.children=[];this.style={setProperty(k,v){this[k]=v}};
  }
  setAttribute(k,v){this[k]=v}
  getAttribute(k){return this[k]??null}
  replaceChildren(){this.children=[]}
  append(e){this.children.push(e)}
  querySelectorAll(selector){
    if(selector==='.disk-id strong')return this.children.filter(p=>p.tag==='details')
      .map(p=>p.children[0].children[0].children[1]);
    return this.children.filter(p=>p.open);
  }
  getBoundingClientRect(){return {width:424,height:56,left:80,right:504,top:100,bottom:156}}
}
const getComputedStyle=()=>({fontSize:'19px'});
const els={},document={documentElement:{clientWidth:1200,clientHeight:800},
    createElement:t=>new E(t),createElementNS:(ns,t)=>new E(t),
    getElementById:id=>els[id]??=new E(id)};
const d={device:'/dev/nvme0',kind:'NVMe',model:'Sample',serial:'<serial>',
         state:'ok',temp:36,capacity:2000000000000,hours:8426,metrics:{cycles:42,hot_minutes:12},
         pci_bdf:'0000:03:00.0',pcie_link:'4.0 ×4',pcie_path:'/sys/test/long/devices/nvme/nvme0'};
const stamp=Date.now()/1000;
const update=(delta=0,rows=[d])=>disks({smart_at:stamp+delta,disks:rows});
update();
let panel=by('drives').children[0];
assert(!panel.open);
panel.open=true;
const [head,detail]=panel.children;
const [ident,grid]=detail.children;
const labelsOf=p=>p.children.map(c=>c.children[0].textContent);
const vals=p=>p.children.map(c=>c.children[1].textContent);
assert.deepEqual(labelsOf(ident),['容量','序列号','总线地址','PCIe 链路','PCIe 路径']);
assert.deepEqual(vals(ident),['2 TB','<serial>','0000:03:00.0','4.0 ×4',d.pcie_path]);
assert.deepEqual(labelsOf(grid),['通电时间','通电次数','已用寿命','可用备用空间','备用空间阈值',
  '异常断电','累计读取','累计写入','介质错误','错误日志条目','严重警告位','高温累计时间']);
assert.equal(vals(grid)[0],'8,426 h');assert.equal(vals(grid)[11],'12 min');
const [id,left,right]=head.children;
const model=id.children[1];
// A 1250px-wide viewport leaves 1060px for the three columns.
const idWidth=()=>Math.max(212,Math.min(1060-2*300,parseFloat(by('drives').style['--model-width'])));
Object.defineProperty(model,'clientWidth',{get:idWidth});
model.scrollWidth=260;
fitDiskNames();
assert.equal(idWidth(),262);
assert.equal((1060-idWidth())/2,399);
assert.equal(model.style.fontSize,'');
model.scrollWidth=518;
fitDiskNames();
assert.equal(idWidth(),460);
assert(parseFloat(model.style.fontSize)>=16&&parseFloat(model.style.fontSize)<17);
model.scrollWidth=700;
fitDiskNames();assert.equal(model.style.fontSize,'13px');
model.scrollWidth=180;
fitDiskNames();assert.equal(model.style.fontSize,'');assert.equal(idWidth(),212);
const [lstats,lplot]=left.children, [rstats,rplot]=right.children;
assert.deepEqual(labelsOf(lstats),['读取速度','写入速度','I/O负载']);
assert.deepEqual(labelsOf(rstats),['读取延迟','写入延迟','实时IOPS']);
assert.equal(lplot.children[0].textContent,'等待下一次采样');
assert.equal(lstats.children[0].children[1].children[0].textContent,'待采样');
const payload={read_mbps:48.8,write_mbps:19.3,busy_pct:14.8,read_ms:.08,write_ms:.21,iops:8426};
d.io={...payload,trend:Object.fromEntries(Object.entries(payload).map(([k,v])=>[k,[null,v*2,v]]))};
update();
assert.equal(by('drives').children[0],panel);
assert(panel.open);
for(const plot of [lplot,rplot]){
  const svg=plot.children[0];
  assert.equal(svg.tag,'svg');
  const keys=plot===lplot?['busy_pct','read_mbps','write_mbps']:['iops','write_ms','read_ms'];
  const {edges}=checkLayers(svg,keys);
  assert.equal(new Set(edges.map(e=>e.stroke)).size,3);
  assert.equal(trendData.get(svg)[0].history.length,2);
}
const tip=by('trendTip');
tip.offsetWidth=160;tip.offsetHeight=60;
showTrend(rplot.children[0],504,115);
assert.equal(tipText(tip),'读取延迟：0.08 ms\n写入延迟：0.21 ms\n实时IOPS：8,426 次/s');
assert.equal(by('fanDot').hidden,true);
showTrend(lplot.children[0],80,115);
assert.equal(tipText(tip),'读取速度：97.6 MB/s\n写入速度：38.6 MB/s\nI/O负载：29.6%');
for(const [key,v] of Object.entries({read_mbps:1210,write_mbps:6,iops:162000,read_ms:null,write_ms:7.25})){
  d.io[key]=v;d.io.trend[key].push(v);
}
d.io.trend.busy_pct.push(100);
update();
const L=trendData.get(lplot.children[0]), R=trendData.get(rplot.children[0]);
assert(L[0].max>=1210&&L[0].max===L[1].max&&L[2].max===100);
assert(R[0].max===R[1].max&&R[1].max>=7.25&&R[2].max>=162000);
showTrend(rplot.children[0],504,115);
assert.equal(tipText(tip),'读取延迟：0.08 ms\n写入延迟：7.25 ms\n实时IOPS：162,000 次/s');
assert.equal(by('trendDot').hidden,false);
assert.equal(by('packageDot').hidden,false);
assert.equal(rstats.children[2].children[1].children[0].textContent,'162,000');
assert.equal(rstats.children[0].children[1].children[0].textContent,'0.08');
const sample=value=>({value,at:stamp});
d.last_good={io:{read_ms:sample(.08)}};
update();
const readStat=()=>rstats.children[0];
assert.equal(readStat().children[1].children[0].textContent,'0.08');
assert(!readStat().className.includes('held'));
assert.match(readStat()['aria-description'],/上次有效读数/);
assert.match(readStat()['aria-description'],/量程/);
assert.equal(trendData.get(rplot.children[0])[0].history.at(-1),.08);
assert.equal(d.io.trend.read_ms.at(-1),null);
d.io.read_ms=0;d.io.trend.read_ms.push(0);
delete d.last_good;
update();
assert.equal(readStat().children[1].children[0].textContent,'0.00');
assert(!readStat().className.includes('held'));
// Carry read and write separately. Do not interpolate before the first value,
// copy a future sample backwards, fill IOPS, or mark held latency with dots.
const before=d.io;
const read=Object.freeze([null,.12,.42,null,null,.93,.08,null]);
const write=Object.freeze([null,null,.17,null,0,null,null,null]);
const iops=Object.freeze([7,15,20,4,0,13,8,null]);
d.io={read_ms:null,write_ms:null,iops:null,trend:{read_ms:read,write_ms:write,iops}};
d.last_good={io:{read_ms:sample(.08),write_ms:sample(0),iops:sample(8)}};
update();
const current=()=>trendData.get(rplot.children[0]);
assert.deepEqual(current()[0].history,[null,.12,.42,.42,.42,.93,.08,.08]);
assert.deepEqual(current()[1].history,[null,null,.17,.17,0,0,0,0]);
assert.deepEqual(current()[2].history,iops);
for(const j of [2,3,4])assert(Math.abs(current()[0].heights[j]-.58)<1e-8);
assert.equal(current()[0].runs.length,1);
assert(!rstats.children[0].className.includes('held'));
assert(!rstats.children[1].className.includes('held'));
assert(rstats.children[2].className.includes('held'));
showTrend(rplot.children[0],80,115);
assert.equal(tipText(tip),'读取延迟：无数据\n写入延迟：无数据\n实时IOPS：7 次/s');
showTrend(rplot.children[0],504,115);
assert.equal(tipText(tip),'读取延迟：0.08 ms\n写入延迟：0.00 ms\n实时IOPS：无数据');
d.io.latency_start={read_ms:4.5,write_ms:0};
update();
assert.equal(current()[0].history[0],4.5);
assert.equal(current()[1].history[0],0);
assert.equal(current()[0].max,8);
assert.equal(current()[1].max,8);
assert.equal(current()[0].history.at(-1),.08);
assert.deepEqual(latencyHistory([null,null,null],undefined,0),[0,0,0]);
assert.deepEqual(latencyHistory([null,null,null]),[null,null,null]);
assert.deepEqual(latencyHistory([null,0,null,.3,null],undefined,.3),[null,0,0,.3,.3]);
d.io=before;
delete d.last_good;
d.metrics.hot_minutes=null;
update(300);
panel=by('drives').children[0];
assert(panel.open);
assert.equal(vals(panel.children[1].children[1])[11],'未提供');
const error={...d,model:'',serial:null,pcie_link:null,state:'error',notes:['读取超时'],
  temp:null,hours:null,metrics:{},last_good:{
    fields:{temp:sample(36),hours:sample(8426),serial:sample('<serial>'),model:sample('Full model name'),
            pcie_link:sample('4.0 ×4')},
    metrics:{hot_minutes:sample(0),cycles:sample(42)}}};
update(400,[error]);
panel=by('drives').children[0];
const identity=panel.children[0].children[0];
assert.equal(identity.children[1].textContent,'Full model name');
assert.match(identity['aria-description'],/Full model name\n上次有效读数/);
assert.equal(identity.children[2].children[0].textContent,'SMART 读取失败');
assert.equal(identity.children[2].children[1].children[1].textContent,'36 °C');
assert.match(identity.children[2].children[1]['aria-description'],/上次有效读数/);
const [attrs,note,metrics]=panel.children[1].children;
assert.equal(note.textContent,'读取超时');
assert.equal(vals(attrs)[1],'<serial>');
assert.equal(vals(attrs)[3],'4.0 ×4');
assert.equal(vals(metrics)[0],'8,426 h');assert.equal(vals(metrics)[1],'42 次');
assert.equal(vals(metrics)[11],'0 min');
assert.match(metrics.children[11]['aria-description'],/上次有效读数/);
assert.equal(vals(metrics)[2],'未读取');
update(500,[d,{...d,device:'/dev/nvme1',model:'Long name'}]);
const names=by('drives').querySelectorAll('.disk-id strong');
for(const name of names)Object.defineProperty(name,'clientWidth',{get:idWidth});
names[0].scrollWidth=226;names[1].scrollWidth=372;fitDiskNames();
assert.equal(names[0].clientWidth,374);
assert.equal(names[1].clientWidth,374);
assert(names.every(name=>name.style.fontSize===''));
update(600,[{device:'/dev/sda',kind:'ATA',metrics:{reallocated:1,pending:0},notes:['SMART'],state:'warn'}]);
const sata=by('drives').children[0];
assert(!sata.open);
assert.deepEqual(labelsOf(sata.children[1].children[2]),['通电时间','重映射扇区 · 05','待处理扇区 · C5']);
assert(!diskPlots.has('/dev/nvme0'));
"""
        subprocess.run(["node","-"],input=script+PLOT_CHECKS+TIP_CHECKS+checks,text=True,check=True,timeout=10)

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
            palette = dict(re.findall(r"--([a-z0-9_-]+):(#[0-9a-f]{6})", theme))
            self.assertEqual(len({palette[k] for k in inks}), 7)
            def contrast(fg,bg):
                a,b = sorted([luminance(palette[fg]), luminance(palette[bg])])
                return (b+.05)/(a+.05)
            backgrounds = ["bg","bg2","bg3","tip"]
            if not i:
                backgrounds.append("card-hover")
                self.assertGreaterEqual(contrast("card-hover","bg2"),1.45)
            for key in ["fg","muted","ok","warn","crit","core-freq"]:
                for bg in backgrounds:
                    self.assertGreaterEqual(contrast(key,bg),4.5,(key,bg))
            for key in inks:
                self.assertGreaterEqual(contrast(key,"bg2"),3.0 if i else 4.5,key)
            for key in ("cpu-usage","cpu-frequency","cpu-temperature","cpu-fan",
                        "mem-used","mem-available","mem-buffer_cache","mem-arc"):
                self.assertGreaterEqual(contrast(key,"bg2"),3.0 if i else 4.5,key)

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the dashboard check at release time")
    def test_dashboard(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();", 1)[0]
        # Run the actual packaged render functions with an in-memory DOM.
        checks = """
const assert=require("node:assert/strict");
class Element {
  constructor(){this.children=[];this.dataset={};this.style={setProperty(k,v){this[k]=v}}}
  setAttribute(k,v){this[k]=v}
  getAttribute(k){return this[k]??null}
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
  const key=trendData.get(svg)[0].key;
  const {fills,edges}=checkLayers(svg,[key]);
  return [fills[0],edges[0]];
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
  memory:{percent:25,total_bytes:8*2**30,used_bytes:2*2**30,available_bytes:6*2**30,trend:[25,25],
    total_trend_bytes:[8*2**30,8*2**30],available_trend_bytes:[6*2**30,6*2**30]}};
dashboard();
assert.deepEqual(values(),['—','—','—','—']);
assert.equal(by('cpuPlot').children[0].className,'empty');
dashboard({cpu:{warming_up:true}},[fan(2),ec(1)]);
assert.equal(top()[0]['aria-description'],'等待下一次采样');
assert.equal(top()[3]['aria-description'],'未检测到');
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
assert.deepEqual(labels('memoryNumbers'),['总计','已用','ZFS ARC','可用']);
assert.equal(by('memoryPercent').textContent,'占用率 25.00%');
assert.equal(knots(by('memoryPlot').children[0].children[1].d),'M0.00 31.50L140.00 31.50V42H0.00Z');
assert.equal(knots(topEdge(ssd)),'M0.00 35.07L140.00 35.18');
assert.equal(knots(topEdge(board)),'M0.00 21.00L140.00 20.58');
assert.equal(ssd.children[1].children[0].children[0].textContent,number(2510));
assert.equal(sources[0].label,'PTWSA TACH3');
const overview=by('cpuPlot').children[0];
assert.deepEqual(trendData.get(overview).map(s=>s.color),['var(--cpu-usage)','var(--cpu-frequency)','var(--cpu-temperature)','var(--cpu-fan)']);
assert.match(overview.children.find(e=>e['data-fill']==='cpu').d,/^M[^C]+ZM/);
const stroke=card=>{
 const row=card.children[1];
 const [area,edge]=pathsOf(row.children[1]);
 assert.equal(row.children[1].color,edge.stroke);
 assert.equal(area.stroke,undefined);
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
assert.equal(knots(pathsOf(split)[0].d),'M0.00 42.00L35.00 31.50V42H0.00ZM105.00 21.00L140.00 31.50V42H105.00Z');
assert.equal(knots(pathsOf(split)[1].d),'M0.00 42.00L35.00 31.50M105.00 21.00L140.00 31.50');
assert.equal(split['aria-label'],'最低 0，最高 50');
assert.equal(knots(pathsOf(plot([0,0]))[1].d),'M0.00 42.00L140.00 42.00');
assert.equal(knots(pathsOf(plot([2500,2500],'RPM'))[0].d),'M0.00 28.88L140.00 28.88V42H0.00Z');
const gaps=plot([null,15,20,NaN,null,Infinity,15,10,null]);
assert.equal(knots(pathsOf(gaps)[0].d),'M17.50 35.70L35.00 33.60V42H17.50ZM105.00 35.70L122.50 37.80V42H105.00Z');
assert.equal((pathsOf(plot(Array(120).fill(42)))[1].d.match(/C/g)||[]).length,119);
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
assert.equal(knots(topEdge(by('resources').children[0])),'M0.00 42.00L140.00 42.00');
assert.equal(values()[2],'106.5');
assert.equal(knots(trendData.get(by('cpuPlot').children[0])[2].runs[0].d),'M0.00 42.00L70.00 21.00L140.00 0.00');
const disk={device:'/dev/nvme1',kind:'NVMe',notes:[],metrics:{},serial:'<SN>',
            pci_bdf:'0000:04:00.0',pcie_path:'/sys/devices/pci0000:00/0000:04:00.0'};
const render=t=>disks({smart_at:t,disks:[disk]});
render(1);
const panel=()=>by('drives').children[0];
const info=()=>panel().children[1].children[0].children.map(e=>e.children[1].textContent);
assert.deepEqual(info(),['未提供',disk.serial,disk.pci_bdf,'未提供',disk.pcie_path]);
panel().open=true;
disk.serial=disk.pci_bdf=disk.pcie_path=null;
render(2);
assert.equal(panel().open,true);
assert.deepEqual(info(),Array(5).fill('未提供'));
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
        subprocess.run(["node", "-"], input=script+PLOT_CHECKS+checks, text=True, check=True, timeout=10)

    def start_http(self):
        status = self.fs / "status.json"
        with patch.object(monitor, "lan_address", return_value="127.0.0.1"):
            http = monitor.server(0, status)
        self.addCleanup(http.server_close)
        worker = threading.Thread(target=http.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(http.shutdown)
        return http, status

    @unittest.skipUnless(shutil.which("node"), "Node.js checks uptime in the shipped page")
    def test_uptime_display(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        header = html.split("<header>")[1].split("</header>")[0]
        self.assertLess(header.index("开机时长"), header.index('id="live"'))
        self.assertIn('id="uptime" hidden',header)
        for key in ("upDays","upHours","upMinutes"):
            self.assertEqual(header.count('id="'+key+'"'),1)
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();",1)[0]
        checks = """
const assert=require('node:assert/strict'),nodes={};
const document={getElementById:id=>nodes[id]??={setAttribute(k,v){this[k]=v}}};
const boot='2026-01-01 08:00:00 +0800';
for(const [sec,expected] of [
  [0,'0/0/0'],[59,'0/0/0'],[60,'0/0/1'],[3599,'0/0/59'],[3600,'0/1/0'],
  [86399,'0/23/59'],[86400,'1/0/0'],[26*86400+8*3600+36*60+12,'26/8/36'],
  [1234*86400+1,'1234/0/0'],[1,'0/0/0']]){
  showUptime(sec,boot);
  assert.equal(by('uptime').hidden,false);
  assert.ok(by('uptime')['aria-description'].includes(boot));
  assert.equal(['upDays','upHours','upMinutes'].map(k=>by(k).textContent).join('/'),expected);
}
for(const missing of [null,undefined,NaN,-1,'10',1.5]){
  showUptime(missing,boot);
  assert.equal(by('uptime').hidden,true);
  assert.equal(by('uptime')['aria-description'],'');
}
"""
        subprocess.run(["node","-"],input=script+checks,text=True,check=True,timeout=10)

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
        self.assertFalse(http.verify_request(None, ("192.0.2.1", 1)))

    def test_host_title(self):
        http, _ = self.start_http()
        app = monitor.Monitor(self.fs)
        for name, expected in [("pve01", "pve01"), ("node2.lan", "node2.lan"),
                               ("a&b<test>", "a&amp;b&lt;test&gt;")]:
            with patch.object(monitor.socket, "gethostname", return_value=name):
                self.assertEqual(app.snapshot()["host"], name)
                conn = HTTPConnection(*http.server_address, timeout=3)
                conn.request("GET", "/", headers={"Host": "192.0.2.1:9571"})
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
