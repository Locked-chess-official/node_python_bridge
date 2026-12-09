"""The generated nodebridge/_node_runtime.py must not contain build-machine paths in bundled
(copy) mode (NODEBRIDGE_BUNDLE_RUNTIME=1), and runtime lookups must ignore recorded paths in
bundled wheels and recorded paths that do not exist.

    python test/test_runtime_info.py -v
"""
import ast
import os
import re
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import load_nodebridge
load_nodebridge.ensure_import()

from nodebridge import __main__ as nbmain  # noqa: E402

ABS_PATH_RE = re.compile(r"""['"](?:[A-Za-z]:[\\/]|/)""")
FORBIDDEN = ("runneradmin", "libnode-prebuilt", "build-via-sdist", "AppData")


def runtime_constants(text: str) -> dict:
    out = {}
    for node in ast.parse(text).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and \
                isinstance(node.targets[0], ast.Name):
            out[node.targets[0].id] = ast.literal_eval(node.value)
    return out


def assert_no_build_paths(tc: unittest.TestCase, text: str):
    for frag in FORBIDDEN:
        tc.assertNotIn(frag, text)
    tc.assertIsNone(ABS_PATH_RE.search(text), text)
    for k, v in runtime_constants(text).items():
        vals = v if isinstance(v, (list, tuple)) else [v]
        for x in vals:
            if isinstance(x, str):
                tc.assertFalse(os.path.isabs(x) or re.match(r"^[A-Za-z]:[\\/]", x), f"{k} = {x!r}")


@unittest.skipUnless(sys.platform == "win32", "bundled wheels are Windows-only")
class BundledRuntimeInfoBuildTest(unittest.TestCase):
    """Builds a wheel through an sdist (like CI) with NODEBRIDGE_BUNDLE_RUNTIME=1."""

    def test_bundled_wheel_runtime_info_has_no_absolute_paths(self):
        tmp = Path(tempfile.mkdtemp(prefix="nb_rtinfo_"))
        env = dict(os.environ)
        env["NODEBRIDGE_BUNDLE_RUNTIME"] = "1"
        env.pop("NODEBRIDGE_BUNDLE_LIBNODE", None)
        r = subprocess.run([sys.executable, "-m", "build", "--sdist", "--outdir", str(tmp / "sdist")],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=900)
        if r.returncode != 0 and "No module named build" in r.stderr:
            self.skipTest("python -m build not installed")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        sdist = next((tmp / "sdist").glob("*.tar.gz"))
        r = subprocess.run([sys.executable, "-m", "pip", "wheel", str(sdist), "-w", str(tmp / "whl"),
                            "--no-deps"], cwd=tmp, env=env, capture_output=True, text=True,
                           timeout=1800)
        self.assertEqual(r.returncode, 0, r.stdout[-4000:] + r.stderr[-4000:])
        import zipfile
        whl = next((tmp / "whl").glob("*.whl"))
        with zipfile.ZipFile(whl) as z:
            text = z.read("nodebridge/_node_runtime.py").decode("utf-8")
        assert_no_build_paths(self, text)
        c = runtime_constants(text)
        self.assertIs(c["BUNDLED"], True)
        self.assertEqual(c["NODE_ENV"], "bundled")
        self.assertIsNone(c["NPM_DIR"])
        self.assertIsNone(c["NODE_EXE"])
        self.assertEqual(c["LIBNODE_DIRS"], [])


class RecordedPathLookupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_recpath_"))
        self.rt = types.SimpleNamespace()
        self._p = mock.patch.object(nbmain, "_runtime_info", lambda: self.rt)
        self._p.start()
        # the installed package (wheel smoke stage) may ship nodebridge/node/node_modules/npm;
        # point the bundled-npm lookup at a path that does not exist so these tests only see
        # the recorded path (BundledNpmPresentTest covers a bundled npm being present)
        self._pb0 = mock.patch.object(nbmain, "_bundled_npm_dir",
                                      lambda: self.tmp / "no_bundled_npm" / "node_modules" / "npm")
        self._pb0.start()
        self._saved = {k: os.environ.get(k) for k in ("NODEBRIDGE_NPM_CLI", "NODEBRIDGE_NODE_DIR")}
        for k in self._saved:
            os.environ.pop(k, None)

    def tearDown(self):
        self._pb0.stop()
        self._p.stop()
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_npm(self, d: Path) -> Path:
        (d / "bin").mkdir(parents=True, exist_ok=True)
        (d / "bin" / "npm-cli.js").write_text("// npm\n")
        return (d / "bin" / "npm-cli.js").resolve()

    def test_recorded_missing_npm_dir_is_ignored(self):
        self.rt.BUNDLED = False
        self.rt.NPM_DIR = str(self.tmp / "does-not-exist" / "deps" / "npm")
        self.assertIsNone(nbmain._recorded("NPM_DIR"))

    def test_recorded_existing_npm_dir_used_in_link_mode(self):
        self.rt.BUNDLED = False
        cli = self.make_npm(self.tmp / "tree" / "deps" / "npm")
        self.rt.NPM_DIR = str(self.tmp / "tree" / "deps" / "npm")
        self.assertEqual(nbmain.find_npm_cli("npm"), cli)

    def test_bundled_ignores_recorded_npm_dir_even_if_it_exists(self):
        cli = self.make_npm(self.tmp / "ci" / "deps" / "npm")
        self.rt.BUNDLED = True
        self.rt.NPM_DIR = str(self.tmp / "ci" / "deps" / "npm")
        self.assertIsNone(nbmain._recorded("NPM_DIR"))
        self.assertNotEqual(nbmain.find_npm_cli("npm"), cli)

    def test_bundled_ignores_recorded_node_exe(self):
        exe = self.tmp / "ci" / "out" / "Release" / "node.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"x")
        (exe.parent / "libnode.dll").write_bytes(b"x")
        self.rt.BUNDLED = True
        self.rt.NODE_ENV = "custom"          # old generated file
        self.rt.NODE_EXE = str(exe)
        self.assertEqual(nbmain._node_env_kind(), "bundled")
        got, tree = nbmain.node_exe_source()
        self.assertNotEqual(got, exe.resolve())
        self.assertIsNone(tree)


class BundledNpmPresentTest(unittest.TestCase):
    """The wheel smoke stage runs the suite against an installed wheel, which may ship the npm
    CLI (nodebridge/node/node_modules/npm). The bundled npm always comes before the recorded
    build-time NPM_DIR (it is matched to the Node.js the wheel ships with); the recorded npm is
    only a fallback when nothing is bundled. Simulate both with a fake bundled npm dir."""

    def setUp(self):
        RecordedPathLookupTest.setUp(self)
        self.bundled_dir = self.tmp / "pkg" / "node" / "node_modules" / "npm"
        self.bundled_cli = RecordedPathLookupTest.make_npm(self, self.bundled_dir)
        self.use_bundled(self.bundled_dir)
        self._saved_src = {k: os.environ.get(k) for k in ("NODE_SOURCE_DIR", "NODE_DIR")}
        for k in self._saved_src:
            os.environ.pop(k, None)

    def tearDown(self):
        self._pb.stop()
        for k, v in self._saved_src.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        RecordedPathLookupTest.tearDown(self)

    def use_bundled(self, d: Path):
        if getattr(self, "_pb", None) is not None:
            self._pb.stop()
        self._pb = mock.patch.object(nbmain, "_bundled_npm_dir", lambda: d)
        self._pb.start()

    def record_npm(self) -> Path:
        d = self.tmp / "tree" / "deps" / "npm"
        cli = RecordedPathLookupTest.make_npm(self, d)
        self.rt.NPM_DIR = str(d)
        return cli

    def test_bundled_npm_beats_recorded_npm_in_link_mode(self):
        self.rt.BUNDLED = False
        recorded = self.record_npm()
        self.assertNotEqual(recorded, self.bundled_cli)
        self.assertEqual(nbmain.find_npm_cli("npm"), self.bundled_cli)

    def test_bundled_npm_beats_recorded_npm_in_bundled_mode(self):
        self.rt.BUNDLED = True
        recorded = self.record_npm()
        self.assertNotEqual(recorded, self.bundled_cli)
        self.assertEqual(nbmain.find_npm_cli("npm"), self.bundled_cli)

    def test_recorded_npm_used_when_nothing_is_bundled(self):
        self.rt.BUNDLED = False
        recorded = self.record_npm()
        self.use_bundled(self.tmp / "pkg" / "node" / "no_npm_here")
        self.assertEqual(nbmain.find_npm_cli("npm"), recorded)

    def test_explicit_override_beats_bundled_and_recorded_npm(self):
        self.rt.BUNDLED = False
        self.record_npm()
        d = self.tmp / "override" / "deps" / "npm"
        cli = RecordedPathLookupTest.make_npm(self, d)
        os.environ["NODEBRIDGE_NPM_CLI"] = str(cli)
        self.assertEqual(nbmain.find_npm_cli("npm"), cli)


if __name__ == "__main__":
    unittest.main()
