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

    def test_section_headings(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        self.assertEqual(re.findall(r"<h2>(.*?)</h2>", html),
                         ["系统资源", "风扇转速", "温度传感器", "硬盘健康"])
        for name in ("fanCount", "tempCount", "diskCount", "kind+'Count'"):
            self.assertNotIn(name, html)
        self.assertIn('id="smartTime"', html)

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
        self.assertIn("#fans.readingsvg,#temps.readingsvg{grid-area:3/1;margin:5px00}", css)
        self.assertIn("#resources.tile{--value-gap:3px}#resources.sub{margin-top:0}", css)

    def test_borderless_trend_tint(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        css = "".join(html.split("<style>")[1].split("</style>")[0].split())
        plot = css.split(".readingsvg{", 1)[1].split("}", 1)[0]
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
class Element {
  constructor(){this.children=[]}
  setAttribute(k,v){this[k]=v}
  append(e){this.children.push(e)}
  replaceChildren(){this.children=[]}
}
const box=new Element();
const document={getElementById:()=>box,createElement:()=>new Element(),createElementNS:()=>new Element()};
function render(cpu) {
  resources({cpu:{trend:Object.freeze(cpu)},frequency:{trend:[3200,3400]},memory:{trend:[2,4]}});
  for(const c of box.children){
    assert.deepEqual(c.children.map(el=>el.className),['label','reading','sub']);
    assert.equal(c.children[0].children.length,0);
    assert.equal(c.children[1].children[0].children[0].textContent,'—');
  }
  const plots=box.children.map(c=>c.children[1].children[1]?.children[0]);
  for(const plot of plots.slice(1))for(const path of plot.children)assert.ok(path.d.startsWith('M0.00 '));
  return plots[0]?.children.map(p=>p.d);
}
for(const points of [[],[null],[null,null],[null,0],[null,null,5]])assert.equal(render(points),undefined);
for(let size=2;size<=120;size++){
  const values=Array.from({length:size},(_,i)=>i%17);
  const expected=render(values);
  for(const d of expected)assert.ok(d.startsWith('M0.00 '));
  assert.deepEqual(render([null,...values]),expected);
  assert.deepEqual(render([null,null,...values]),expected);
}
const [area,line]=render([null,0,25,null,50,25,null]);
assert.equal(line,'M0.00 42.00L28.00 31.50M84.00 21.00L112.00 31.50');
assert.equal(area,'M0.00 42.00L28.00 31.50V42H0.00ZM84.00 21.00L112.00 31.50V42H84.00Z');
assert.equal(render([null,0,50,100])[1],'M0.00 42.00L70.00 21.00L140.00 0.00');
assert.equal(render([10,10])[1],'M0.00 37.80L140.00 37.80');
assert.equal(render([9,10,11])[1],'M0.00 38.22L70.00 37.80L140.00 37.38');
const resourceLine=i=>box.children[i].children[1].children[1].children[0].children[1].d;
assert.equal(resourceLine(1),'M0.00 13.40L140.00 11.62');
assert.equal(resourceLine(2),'M0.00 41.16L140.00 40.32');
resources({frequency:{trend:[0,2350,4700]}});
assert.equal(resourceLine(1),'M0.00 42.00L70.00 21.00L140.00 0.00');
resources({frequency:{trend:[1175,1175]}});
assert.equal(resourceLine(1),'M0.00 31.50L140.00 31.50');
for(const values of [[0,50,100],[67.4,67.4],[67.3,67.4,67.5],[25,null,75]]){
  resources({cpu:{trend:values},memory:{trend:values}});
  assert.equal(resourceLine(2),resourceLine(0));
}
"""
        subprocess.run(["node", "-"], input=script+checks, text=True, check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node.js exercises the packaged dashboard")
    def test_hover_readings(self):
        html = (self.pkg / "usr/lib/minisforum-monitor/dashboard.html").read_text()
        script = html.split("<script>")[1].split("</script>")[0].rsplit("refresh();", 1)[0]
        checks = """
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
const data={cpu:{trend:[null,0,25,null,75,100],percent:100},
  frequency:{trend:[1000,3250,4700]},memory:{trend:[20,67.4,90]}};
resources(data);
const cpu=chart('resources');
move(cpu,10);
assert.equal(tip.textContent,'0.0%');
assert.equal(guide.hidden,false);
assert.equal(dot.hidden,false);
assert.equal(dot.style.top,'56px');
assert.equal(guide.style.left,'10px');
assert.equal(parseFloat(tip.style.left)+10,8);
move(cpu,60);
assert.equal(guide.style.left,'85px');
assert.equal(tip.textContent,'25.0%');
assert.equal(dot.style.top,'42px');
assert.equal(dot.style.color??guide.style.color,ink.blue);
move(cpu,160);
assert.equal(tip.textContent,'无数据');
assert.equal(dot.hidden,true);
move(cpu,310);
assert.equal(tip.textContent,'100.0%');
assert.equal(dot.style.top,'0px');
assert.equal(parseFloat(tip.style.left)+310+tip.offsetWidth,312);
assert.equal(by('resources').children[0].children[1].children[0].children[0].textContent,'100.0');
move(chart('resources',1),160);
assert.equal(tip.textContent,'3.25 GHz');
assert.ok(Math.abs(parseFloat(dot.style.top)-56*(1-3.25/4.7))<1e-6);
move(chart('resources',2),160);
assert.equal(tip.textContent,'67.4%');
assert.ok(Math.abs(parseFloat(dot.style.top)-56*(1-0.674))<1e-6);
sensors([{kind:'fan',chip:'ms03_it5571',channel:'fan3',trend:[0,2510,3000],value:3000}],'fan');
move(chart('fans'),160);
assert.equal(tip.textContent,number(2510,' RPM'));
assert.ok(Math.abs(parseFloat(dot.style.top)-56*(1-2510/8000))<1e-6);
// Samples outside the plot still have their true value in both readouts.
resources({frequency:{avg_mhz:5100,trend:[2350,null,5100]}});
move(chart('resources',1),10);
assert.equal(tip.textContent,'2.35 GHz');assert.equal(dot.style.top,'28px');
move(chart('resources',1),160);
assert.equal(tip.textContent,'无数据');assert.equal(dot.hidden,true);
move(chart('resources',1),310);
assert.equal(tip.textContent,'5.10 GHz');assert.equal(dot.style.top,'0px');
assert.equal(by('resources').children[1].children[1].children[0].children[0].textContent,'5.10');
sensors(['fan1','fan3'].map(channel=>({kind:'fan',chip:'ms03_it5571',channel,
  trend:[0,4000,8000,8200],value:8200})),'fan');
for(let n=0;n<2;n++){
  const fan=chart('fans',n);
  for(const [x,rpm,y] of [[10,0,56],[110,4000,28],[210,8000,0],[310,8200,0]]){
    move(fan,x);
    assert.equal(tip.textContent,number(rpm,' RPM'));assert.equal(dot.style.top,y+'px');
  }
  assert.equal(by('fans').children[n].children[1].children[0].children[0].textContent,number(8200));
}
const temp={chip:'coretemp',kind:'temp',channel:'temp1',label:'Package id 0',value:107.5,trend:[-5,50,107.5]};
sensors([temp],'temp');
const hot=chart('temps',1);
move(hot,10);assert.equal(tip.textContent,'-5 °C');assert.equal(dot.style.top,'56px');
move(hot,160);assert.equal(tip.textContent,'50 °C');assert.equal(dot.style.top,'28px');
move(hot,310,20,{...rect,top:2,bottom:40,height:38});
assert.equal(guide.style.height,'38px');
assert.equal(tip.textContent,'107.5 °C');assert.equal(dot.style.top,'0px');
assert.ok(parseFloat(tip.style.top)>0);
move(cpu,85);
const old=cpu;
resources({cpu:{trend:[0,33.3,64,80,90],percent:90}});
target=chart('resources');target.rect=rect;
assert.notEqual(old,target);
restoreTrend();
assert.equal(tip.textContent,'33.3%');
assert.equal(guide.hidden,false);
target=null;
window.events.scroll();assert.equal(guide.hidden,true);
for(const [dispatcher,key] of [[window,'blur'],[document,'pointerleave'],[document,'pointercancel'],[document,'keydown']]){
  move(hot,160);assert.equal(guide.hidden,false);
  dispatcher.events[key]({key:'Escape'});assert.equal(guide.hidden,true);
}
move(hot,160);move(new Element(),160);assert.equal(guide.hidden,true);
const all=Array.from({length:120},(_,i)=>i%101);
resources({cpu:{trend:all}});
for(let i=0;i<120;i++){
  move(chart('resources'),10+300*i/119);
  assert.equal(tip.textContent,all[i].toFixed(1)+'%');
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
            for k in inks + ["fg","muted","ok","warn","crit"]:
                a,b = sorted([luminance(palette[k]), luminance(palette["bg2"])])
                self.assertGreaterEqual((b+0.05)/(a+0.05), 3.0 if i and k in inks else 4.5, k)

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
const pathsOf=svg=>{
  assert.equal(svg.children.length,1);
  const layer=svg.children[0];
  assert.equal(Number(layer.opacity),0.42);
  assert.equal(layer.children.length,2);
  return layer.children;
};
const topEdge=card=>pathsOf(card.children[1].children[1])[1].d;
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
assert.equal(topEdge(cards()[2]),'M0.00 31.50L140.00 31.50');
const stroke=row=>{
  assert.equal(row.className,'reading');
  const [area,edge]=pathsOf(row.children[1]);
  // The two shapes must share a single opacity to avoid a darker seam.
  for(const path of [area,edge]){
    for(const attr of ['opacity','fill-opacity','stroke-opacity'])assert.equal(path[attr],undefined);
  }
  assert.equal(edge['stroke-width'],'1.2');
  assert.equal(area.fill,edge.stroke);
  assert.equal(row.children[1].color,area.fill);
  assert.equal(edge.fill,'none');
  assert.equal(edge['vector-effect'],'non-scaling-stroke');
  assert.equal(area.stroke,undefined);
  return edge.stroke;
};
assert.match(topEdge(cards()[0]),/^M[^L]+M/);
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
const resourceStrokes=cards().map(card=>stroke(card.children[1]));
const sensorCount=id=>by(id).children.filter(c=>c.className==='tile').length;
const sensorStrokes=id=>by(id).children.map(card=>{
  assert.deepEqual(card.children.map(c=>c.className),['label','reading']);
  const [title,row]=card.children;
  assert.equal(title.childElementCount,0);
  assert.doesNotMatch(title.textContent,/^(coretemp|acpitz|ms03_it5571|fan[0-9]+|temp[0-9]+)$/);
  return stroke(row);
});
const fan=n=>({kind:'fan',chip:'ms03_it5571',channel:'fan'+n,label:'PTWSA TACH'+n,
               value:1300,trend:[1320,1300]});
sensors([fan(1),fan(2),fan(3)],'fan');
const fans=sensorStrokes('fans');
assert.deepEqual(fans,[ink.mint,ink.mint]);
for(const card of by('fans').children)assert.equal(topEdge(card),'M0.00 35.07L140.00 35.18');
assert.equal(sensorCount('fans'),2);
const fanLabels=()=>by('fans').children.map(c=>c.children[0].textContent);
const rpm=()=>by('fans').children.map(c=>c.children[1].children[0].children[0].textContent);
assert.deepEqual(fanLabels(),['CPU风扇','SSD风扇']);
const rev=[{...fan(3),value:2510},{...fan(2),value:1750},{...fan(1),label:'fan1',value:2103}];
sensors(rev,'fan');
assert.deepEqual(fanLabels(),['CPU风扇','SSD风扇']);
assert.deepEqual(rpm(),[number(2103),number(2510)]);
assert.deepEqual(sensorStrokes('fans'),fans);
assert.equal(rev[0].label,'PTWSA TACH3');
sensors([fan(2)],'fan');
assert.equal(sensorCount('fans'),0);
assert.equal(by('fans').children[0].className,'empty');
sensors([{...fan(3),value:null}],'fan');
assert.deepEqual(fanLabels(),['SSD风扇']);
assert.deepEqual(rpm(),['—']);
assert.equal(by('fans').children[0].children[1].children[0].children[1].textContent,'读取失败');
const temp=(chip,n,label)=>({kind:'temp',chip,channel:'temp'+n,label,value:51});
const ec=n=>temp('ms03_it5571',n,'EC '+n);
const core=(id,n)=>temp('coretemp',n,'Core '+id);
const acpi=temp('acpitz',1,'temp1'),pkg=temp('coretemp',1,'Package id 0');
const probes=[acpi,pkg,...Array.from({length:18},(_,i)=>core(i*2,i+2))]
             .map(s=>({...s,trend:[50,51]}));
sensors(probes,'temp');
const [board,pack,...cores]=sensorStrokes('temps');
for(const c of by('temps').children){
  assert.equal(topEdge(c),'M0.00 21.00L140.00 20.58');
}
assert.equal(probes[0].label,'temp1');
assert.equal(probes[1].label,'Package id 0');
assert.equal(by('temps').children[1].children[0].textContent,'CPU Package');
assert.equal(probes[14].channel,'temp14');
assert.equal(by('temps').children[14].children[0].textContent,'Core 24');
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
  assert.equal(tiles[1].children[0].textContent,'CPU Package');
  assert.equal(stroke(tiles[1-missing].children[1]),ink.peach);
  assert.deepEqual(tiles.slice(2).map(c=>stroke(c.children[1])),cores);
}
const gpu={...temp('xe',1,'GPU'),trend:[50,51]};
sensors([gpu,probes[2]],'temp');
assert.equal(stroke(by('temps').children[2].children[1]),ink.pink);
assert.equal(stroke(by('temps').children[3].children[1]),ink.lime);
sensors([{...acpi,value:-5,trend:[-5,-5]},{...pkg,value:106.5,trend:[-5,50,106.5]}],'temp');
const [cold,hot]=by('temps').children;
assert.equal(cold.children[1].children[0].children[0].textContent,number(-5));
assert.equal(topEdge(cold),'M0.00 42.00L140.00 42.00');
assert.equal(hot.children[1].children[0].children[0].textContent,number(106.5));
assert.equal(hot.children[1].children[1]['aria-label'],'最低 -5，最高 106.5');
assert.equal(topEdge(hot),'M0.00 42.00L70.00 21.00L140.00 0.00');
const inputs=[core(12,2),ec(3),core(2,13),pkg,ec(1),temp('xe',1,'GPU'),
              ec(4),core(0,4),acpi,core(10,3),ec(2),core(1,9)];
const labels=()=>by('temps').children.map(e=>e.children[0].textContent);
sensors(inputs,'temp');
assert.deepEqual(labels(),['ACPI 温度','CPU Package','P-Core 1','Core 1','Core 2',
                           'Core 10','P-Core 4','GPU']);
assert.equal(sensorCount('temps'),8);
const ids=[0,4,8,12,16,17,18,19,20,21,22,23,32,33,34,35];
const physical=ids.map((id,i)=>Object.freeze({...core(id,30-i),value:30+i,trend:[29+i,30+i]}));
sensors([probes[1],...physical.slice().reverse(),probes[0]],'temp');
assert.deepEqual(labels(),['ACPI 温度','CPU Package',
  'P-Core 1','P-Core 2','P-Core 3','P-Core 4',
  'E-Core 1','E-Core 2','E-Core 3','E-Core 4','E-Core 5','E-Core 6','E-Core 7','E-Core 8',
  'L-Core 1','L-Core 2','L-Core 3','L-Core 4']);
assert.deepEqual(sensorStrokes('temps').slice(2),Array(16).fill(ink.pink));
for(const [i,s] of physical.entries()){
  const row=by('temps').children[i+2].children[1];
  assert.equal(row.children[0].children[0].textContent,number(s.value));
  assert.equal(trendData.get(row.children[1]).history,s.trend);
  assert.equal(s.label,'Core '+ids[i]);
}
sensors([physical[15],physical[6],physical[1],temp('xe',1,'Core 16')],'temp');
assert.deepEqual(labels().slice(2),['P-Core 2','E-Core 3','L-Core 4','Core 16']);
sensors([ec(4),core(5,2),acpi],'temp');
assert.equal(sensorCount('temps'),2);
assert.deepEqual(labels(),['ACPI 温度','CPU Package','Core 5']);
assert.equal(by('temps').children[1].className,'tile absent');
sensors([ec(1),ec(2),ec(3),ec(4)],'temp');
assert.equal(sensorCount('temps'),0);
assert.equal(by('temps').children[0].className,'empty');
sensors([{kind:'fan',chip:'ms03_it5571',channel:'fan1',label:'TACH1',value:0}],'fan');
assert.equal(sensorCount('fans'),1);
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
