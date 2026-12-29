# SPDX-License-Identifier: GPL-2.0-only
"""Exercise the release job offline with a fake gh and the locally built DEB."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

# Only the isolated test directory can be modified. Never fall through to a real gh.
FAKE_GH = r'''#!/usr/bin/python3
import json, os, shutil, sys
from pathlib import Path
root = Path(os.environ["FIXTURES"])
state = root / "state"
data = json.loads(state.read_text())
args = sys.argv[1:]
if args[0:2] == ["release","download"]:
    for f in (root / "dist").iterdir():
        shutil.copyfile(f, f.name)
elif "--method" in args:
    assert args[2]=="DELETE"
    path=args[-1].split("repo/")[1]
    data["deleted"].append(path)
    if path.startswith("releases/"):
        data["releases"]=[v for v in data["releases"] if str(v["id"])!=path.split("/")[-1]]
    state.write_text(json.dumps(data))
elif "--paginate" in args:
    key=args[-1].split("repo/")[1].split("?")[0]
    print(json.dumps(data[key][:1]))
    print(json.dumps(data[key][1:]))
elif "commits/" in args[1]:
    print(data["sha"])
elif args[1].endswith("/latest"):
    print(data["refresh_id"] if "--jq" in args else json.dumps(data["releases"][0]))
else:
    raise SystemExit(1)
'''


@unittest.skipUnless(shutil.which("jq"), "Release jobs use jq")
class Retention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        gh = self.root / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        shutil.copytree(ROOT / "dist", self.root / "dist")
        self.checksum, = (self.root / "dist").glob("*.deb.sha256")
        self.tag = "v" + self.checksum.name.split("_")[1]
        current = dict(id=16, tag_name=self.tag, published_at="2026-03-02", draft=False, prerelease=False)
        old = dict(current, id=13, tag_name="v0.0.1-3", published_at="2026-02-02")
        draft = dict(old, id=12, tag_name="v0.0.1-2", draft=True, published_at=None)
        self.data = dict(sha="abc", refresh_id=16, deleted=[], releases=[current,old,draft],
                         tags=[dict(name=n) for n in (self.tag,old["tag_name"],draft["tag_name"],
                                                     "v0.0.1-1","v999.0.0-1","unrelated")])

    def run_job(self, success):
        state = self.root / "state"
        state.write_text(json.dumps(self.data))
        result = subprocess.run(["bash",str(ROOT / "packaging/keep-latest.sh"),self.tag],
            cwd=self.root, env=dict(PATH=str(self.root)+os.pathsep+os.environ["PATH"],
                                    FIXTURES=str(self.root),GITHUB_SHA="abc",GITHUB_REPOSITORY="test/repo"),
            text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode==0,success,result.stdout+result.stderr)
        return json.loads(state.read_text())["deleted"]

    def test_old_release_and_orphan_only(self):
        self.assertEqual(self.run_job(True),["releases/13","git/refs/tags/v0.0.1-3","git/refs/tags/v0.0.1-1"])

    def test_invalid_checksum(self):
        self.checksum.write_text("corrupt")
        self.assertEqual(self.run_job(False),[])

    def test_prerelease_or_stale(self):
        self.data["releases"][0]["prerelease"]=True
        self.assertEqual(self.run_job(False),[])
        self.data["releases"][0]["prerelease"]=False
        self.data["refresh_id"]=17
        self.assertEqual(self.run_job(False),[])
        self.data.update(refresh_id=16,sha="wrong")
        self.assertEqual(self.run_job(False),[])
