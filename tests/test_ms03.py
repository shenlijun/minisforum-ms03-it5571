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

    def test_memory_available(self):
        m = monitor.Monitor(self.fs / "sys")
        self.write("proc/meminfo", "MemTotal: 8388608 kB\nMemFree: 16 kB\n"
                   "MemAvailable: 6291456 kB\nSwapTotal: 1024 kB")
        self.assertEqual(m.snapshot()["resources"]["memory"],
                         dict(total_bytes=8 << 30, used_bytes=2 << 30,
                              available_bytes=6 << 30, percent=25, trend=[25]))
        for info in ("MemTotal: 1 kB", "MemTotal: 1 kB\nMemAvailable: 2 kB",
                     "MemTotal: 0 kB\nMemAvailable: 0 kB"):
            self.write("proc/meminfo", info)
            self.assertIsNone(m.snapshot()["resources"]["memory"]["percent"])
        self.write("proc/meminfo", "MemTotal: 10 kB\nMemAvailable: 0 kB")
        self.assertEqual(m.snapshot()["resources"]["memory"]["percent"], 100)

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

    def test_fan_grid(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertIn("#fans,#temps{grid-template-columns:repeat(2,minmax(0,1fr))}", css)
        self.assertIn("#fans.tile:only-child,#fans.empty{grid-column:1/-1}", css)

    def test_temperature_grid(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        self.assertIn("#temps{grid-template-columns:repeat(2,minmax(0,1fr))}", css)
        self.assertIn("@media(min-width:791px){#temps{grid-template-columns:repeat(4,minmax(0,1fr))}"
                      "#temps>.tile:nth-child(-n+2){grid-column:span2}", css)
        self.assertIn("@media(max-width:355px){#temps>.tile:nth-child(n+3){grid-column:1/-1}}", css)

    def test_trend_contrast(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        background = re.search(r"--bg2:(#[0-9a-f]{6})", html)[1]
        palette = re.search(r"const ink=\{([^}]+)\}", html)[1]
        colors = re.findall(r"#[0-9a-f]{6}", palette)
        self.assertEqual(len(set(colors)), 7)

        def luminance(color):
            def linear(v):
                return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
            r, g, b = (linear(v / 255) for v in bytes.fromhex(color[1:]))
            return 0.2126 * r + 0.7152 * g + 0.0722 * b

        for color in colors:
            contrast = (luminance(color) + 0.05) / (luminance(background) + 0.05)
            self.assertGreaterEqual(contrast, 4.5, color)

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
const cards=()=>by('resources').children;
const readings=()=>cards().map(c=>c.children[1].children[0].children[0].textContent);
resources();
assert.deepEqual(readings(),['—','—','—']);
resources({cpu:{warming_up:true}});
assert.equal(cards()[0].children[2].textContent,'等待下一次采样');
resources({cpu:{percent:0,logical_cpus:16,trend:[25,null,0]},
           frequency:{avg_mhz:3250,min_mhz:800,max_mhz:5100,trend:[3000,3250]},
           memory:{percent:25,total_bytes:8*2**30,used_bytes:2*2**30,trend:[25,25]}});
assert.deepEqual(readings(),['0.0','3.25','25.0']);
assert.match(cards()[0].children[2].textContent,/16 个逻辑 CPU/);
assert.match(cards()[1].children[2].textContent,/0.80–5.10 GHz/);
assert.equal(cards()[2].children[2].textContent,'已用 2.00 / 8.00 GiB');
assert.match(cards()[0].children[1].children[1].children[0].d,/^M[^L]+M/);
const stroke=row=>row.children[1].children[0].stroke;
const resourceStrokes=cards().map(card=>stroke(card.children[1]));
const sensorStrokes=id=>by(id).children.map(card=>stroke(card.children[2]));
const fan=n=>({kind:'fan',chip:'ms03_it5571',channel:'fan'+n,label:'PTWSA TACH'+n,
               value:1300,trend:[1320,1300]});
sensors([fan(1),fan(2),fan(3)],'fan');
const fans=sensorStrokes('fans');
assert.deepEqual(fans,[ink.mint,ink.mint]);
assert.equal(by('fanCount').textContent,2);
const fanLabels=()=>by('fans').children.map(c=>c.children[0].children[0].textContent);
const rpm=()=>by('fans').children.map(c=>c.children[2].children[0].children[0].textContent);
assert.deepEqual(fanLabels(),['CPU风扇','SSD风扇']);
const rev=[{...fan(3),value:2510},{...fan(2),value:1750},{...fan(1),label:'fan1',value:2103}];
sensors(rev,'fan');
assert.deepEqual(fanLabels(),['CPU风扇','SSD风扇']);
assert.deepEqual(rpm(),[number(2103),number(2510)]);
assert.deepEqual(sensorStrokes('fans'),fans);
assert.equal(rev[0].label,'PTWSA TACH3');
sensors([fan(2)],'fan');
assert.equal(by('fanCount').textContent,0);
assert.equal(by('fans').children[0].className,'empty');
sensors([{...fan(3),value:null}],'fan');
assert.deepEqual(fanLabels(),['SSD风扇']);
assert.deepEqual(rpm(),['—']);
assert.equal(by('fans').children[0].children[2].children[0].children[1].textContent,'读取失败');
const temp=(chip,n,label)=>({kind:'temp',chip,channel:'temp'+n,label,value:51});
const ec=n=>temp('ms03_it5571',n,'EC '+n);
const core=(id,n)=>temp('coretemp',n,'Core '+id);
const acpi=temp('acpitz',1,'temp1'),pkg=temp('coretemp',1,'Package id 0');
const probes=[acpi,pkg,...Array.from({length:18},(_,i)=>core(i*2,i+2))]
             .map(s=>({...s,trend:[50,51]}));
sensors(probes,'temp');
const [board,pack,...cores]=sensorStrokes('temps');
assert.deepEqual(resourceStrokes,[ink.blue,ink.gold,ink.violet]);
assert.deepEqual([board,pack],[ink.peach,ink.peach]);
assert.deepEqual(cores,Array(18).fill(ink.pink));
assert.equal(new Set([...resourceStrokes,fans[0],board,cores[0]]).size,6);
sensors([...probes].reverse(),'temp');
assert.deepEqual(sensorStrokes('temps'),[board,pack,...cores]);
for(const missing of [0,1]){
  sensors(probes.filter((_,i)=>i!==missing),'temp');
  const tiles=by('temps').children;
  assert.equal(tiles[missing].className,'tile absent');
  assert.equal(stroke(tiles[1-missing].children[2]),ink.peach);
  assert.deepEqual(tiles.slice(2).map(c=>stroke(c.children[2])),cores);
}
const gpu={...temp('xe',1,'GPU'),trend:[50,51]};
sensors([gpu,probes[2]],'temp');
assert.equal(stroke(by('temps').children[2].children[2]),ink.pink);
assert.equal(stroke(by('temps').children[3].children[2]),ink.lime);
const inputs=[core(12,2),ec(3),core(2,13),pkg,ec(1),temp('xe',1,'GPU'),
              ec(4),core(0,4),acpi,core(10,3),ec(2),core(1,9)];
const labels=()=>by('temps').children.map(e=>e.children[0].children[0].textContent);
sensors(inputs,'temp');
assert.deepEqual(labels(),['temp1','Package id 0','Core 0','Core 1','Core 2',
                           'Core 10','Core 12','GPU']);
assert.equal(by('tempCount').textContent,8);
sensors([ec(4),core(5,2),acpi],'temp');
assert.equal(by('tempCount').textContent,2);
assert.deepEqual(labels(),['temp1','Package id 0','Core 5']);
assert.equal(by('temps').children[1].className,'tile absent');
sensors([ec(1),ec(2),ec(3),ec(4)],'temp');
assert.equal(by('tempCount').textContent,0);
assert.equal(by('temps').children[0].className,'empty');
sensors([{kind:'fan',chip:'ms03_it5571',channel:'fan1',label:'TACH1',value:0}],'fan');
assert.equal(by('fanCount').textContent,1);
assert.deepEqual(rpm(),['0']);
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
