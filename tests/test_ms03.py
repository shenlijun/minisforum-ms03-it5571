# SPDX-License-Identifier: GPL-2.0-only
"""Test the DEB payload without loading a module or touching physical hardware."""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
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
        self.write(self.chip + "temp1_input", "42000")
        self.write(self.chip + "pwm1_input", "100")
        self.write("run/systemd/system/marker")
        self.write("lib/modules/test/build/Makefile")
        self.write("lib/modules/next/build/Makefile")
        self.stub("uname", "echo test")
        self.stub("dkms", """
case "$1" in
    status) if [ -f registered ]; then echo 'minisforum-ms03-it5571/0.1.0: added'; fi ;;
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
        for file in ("smart.py", "monitor.py", "dashboard.html"):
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
        self.assertIn("1/4", out)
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
        self.assertEqual([s["value"] for s in data["sensors"]], [0, 1380, 42.0])
        self.write(self.chip + "fan1_input", "65535")
        self.assertEqual(m.snapshot()["sensors"][0]["trend"], [0, None])
        self.write(self.chip + "name", "other")
        self.assertIn("IT5571", m.snapshot()["warning"])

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

    def test_http(self):
        status = self.fs / "status.json"
        with patch.object(monitor, "lan_address", return_value="127.0.0.1"):
            http = monitor.server(0, status)
        self.addCleanup(http.server_close)
        worker = threading.Thread(target=http.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(http.shutdown)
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
