"""Which real ``node`` executable `python -m nodebridge npm|npx` uses (find_node_exe /
prepare_npm_env / run_npm), and an end-to-end npm lifecycle + node-gyp run on Windows.

    python test/test_node_exe.py -v

Unit tests use temporary fixture trees and a fake _node_runtime; they simulate Windows and
Linux/macOS (custom tree vs system libnode) on any OS. Nothing is written into src/nodebridge/.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import load_nodebridge
load_nodebridge.ensure_import()

import nodebridge  # noqa: E402
from nodebridge import __main__ as nbmain  # noqa: E402

IS_WIN = sys.platform == "win32"
_ENV_KEYS = ("NODEBRIDGE_NODE_EXE", "NODE_SOURCE_DIR", "NODE_DIR", "PATH", "NODE",
             "npm_node_execpath", "NODEBRIDGE_NODE_DIR", "npm_config_nodedir")


def make_tree(root: Path, exe: str, with_dll: bool = True) -> Path:
    """Fake Node.js tree: <root>/out/Release/<exe> (+ libnode.dll)."""
    out = root / "out" / "Release"
    out.mkdir(parents=True, exist_ok=True)
    (out / exe).write_bytes(b"fake node")
    if with_dll:
        (out / "libnode.dll").write_bytes(b"fake dll")
    return out / exe


class NodeExeResolutionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_nodeexe_"))
        self._saved = {k: os.environ.get(k) for k in _ENV_KEYS}
        for k in _ENV_KEYS:
            if k != "PATH":
                os.environ.pop(k, None)
        self.pkg = self.tmp / "pkg"            # simulated installed nodebridge/ directory
        self.pkg.mkdir()
        self.rt = types.SimpleNamespace()
        self._patches = [
            mock.patch.object(nbmain, "_runtime_info", lambda: self.rt),
            mock.patch.object(nbmain, "_bundled_node_exe", lambda: self.pkg / "node.exe"),
            mock.patch.object(nbmain, "_npm_nodedir", lambda: None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def platform(self, win: bool):
        p = mock.patch.object(nbmain, "_is_win", lambda: win)
        p.start()
        self.addCleanup(p.stop)

    def bundle(self):
        (self.pkg / "node.exe").write_bytes(b"bundled")
        (self.pkg / "libnode.dll").write_bytes(b"dll")
        return (self.pkg / "node.exe").resolve()

    # -- Windows -------------------------------------------------------------------
    def test_windows_bundled_only(self):
        self.platform(True)
        self.rt.NODE_ENV, self.rt.NODE_EXE = "prebuilt", None
        exe = self.bundle()
        self.assertEqual(nbmain.find_node_exe(), exe)
        self.assertEqual(nodebridge.node_exe(), str(exe))

    def test_windows_priority(self):
        self.platform(True)
        bundled = self.bundle()
        recorded = make_tree(self.tmp / "recorded", "node.exe").resolve()
        self.rt.NODE_ENV, self.rt.NODE_EXE = "custom", str(recorded)
        self.assertEqual(nbmain.find_node_exe(), recorded)             # build-time tree > bundled
        local = make_tree(self.tmp / "local", "node.exe").resolve()
        os.environ["NODE_SOURCE_DIR"] = str(self.tmp / "local")
        self.assertEqual(nbmain.find_node_exe(), local)                # configured local repo wins
        explicit = make_tree(self.tmp / "explicit", "node.exe").resolve()
        os.environ["NODEBRIDGE_NODE_EXE"] = str(explicit)
        self.assertEqual(nbmain.find_node_exe(), explicit)
        for k in ("NODEBRIDGE_NODE_EXE", "NODE_SOURCE_DIR"):
            del os.environ[k]
        self.rt.NODE_EXE = None
        self.assertEqual(nbmain.find_node_exe(), bundled)

    def test_windows_exe_without_libnode_is_skipped(self):
        self.platform(True)
        self.rt.NODE_ENV, self.rt.NODE_EXE = "prebuilt", None
        make_tree(self.tmp / "nodll", "node.exe", with_dll=False)
        os.environ["NODE_SOURCE_DIR"] = str(self.tmp / "nodll")
        self.assertIsNone(nbmain.find_node_exe())
        exe = self.bundle()
        self.assertEqual(nbmain.find_node_exe(), exe)

    def test_windows_path_node_is_never_used(self):
        self.platform(True)
        self.rt.NODE_ENV, self.rt.NODE_EXE = "prebuilt", None
        bin_ = self.tmp / "sysnode"
        bin_.mkdir()
        (bin_ / "node.exe").write_bytes(b"system")
        (bin_ / "libnode.dll").write_bytes(b"x")
        os.environ["PATH"] = str(bin_) + os.pathsep + os.environ.get("PATH", "")
        self.assertIsNone(nbmain.find_node_exe())

    def test_windows_old_runtime_info_without_node_env(self):
        self.platform(True)
        self.rt = types.SimpleNamespace(BUNDLED=True)     # setup.py before NODE_ENV existed
        exe = self.bundle()
        self.assertEqual(nbmain.find_node_exe(), exe)

    def test_windows_prepare_npm_env_sets_path_node_execpath(self):
        self.platform(True)
        self.rt.NODE_ENV, self.rt.NODE_EXE = "prebuilt", None
        exe = self.bundle()
        os.environ["NODE"] = "C:/poison/node.exe"
        got = nbmain.prepare_npm_env(["install"])
        self.assertEqual(got, exe)
        self.assertEqual(os.environ["NODE"], str(exe))
        self.assertEqual(os.environ["npm_node_execpath"], str(exe))
        self.assertEqual(os.path.normcase(os.environ["PATH"].split(os.pathsep)[0]),
                         os.path.normcase(str(exe.parent)))

    def test_windows_run_npm_fails_clearly_without_node_exe(self):
        self.platform(True)
        self.rt.NODE_ENV, self.rt.NODE_EXE = "prebuilt", None
        cli = self.tmp / "npm-cli.js"
        cli.write_text("")
        err = io.StringIO()
        with mock.patch.object(nbmain, "find_npm_cli", lambda tool="npm": cli), \
                mock.patch.object(nbmain, "run_file") as run_file, redirect_stderr(err):
            self.assertEqual(nbmain.run_npm("npm", ["install"]), 127)
        run_file.assert_not_called()
        self.assertIn("no node.exe", err.getvalue())
        self.assertIn("NODEBRIDGE_NODE_EXE", err.getvalue())

    def test_windows_run_npm_rewrites_exec_path(self):
        self.platform(True)
        self.rt.NODE_ENV, self.rt.NODE_EXE = "prebuilt", None
        exe = self.bundle()
        cli = self.tmp / "npm-cli.js"
        cli.write_text("")
        with mock.patch.object(nbmain, "find_npm_cli", lambda tool="npm": cli), \
                mock.patch.object(nbmain, "run_file", return_value=0) as run_file:
            self.assertEqual(nbmain.run_npm("npm", ["--version"]), 0)
        prelude = run_file.call_args.kwargs["prelude"]
        self.assertIn(f"process.execPath = {json.dumps(str(exe))}", prelude)

    # -- Linux / macOS ---------------------------------------------------------------
    def test_unix_system_libnode_never_overrides(self):
        self.platform(False)
        self.rt.NODE_ENV, self.rt.NODE_EXE = "system", None
        tree_exe = make_tree(self.tmp / "tree", "node", with_dll=False)
        os.environ["NODE_SOURCE_DIR"] = str(self.tmp / "tree")
        os.environ["NODEBRIDGE_NODE_EXE"] = str(tree_exe)
        self.assertIsNone(nbmain.find_node_exe())
        before = {k: os.environ.get(k) for k in ("PATH", "NODE", "npm_node_execpath")}
        self.assertIsNone(nbmain.prepare_npm_env(["install"]))
        self.assertEqual({k: os.environ.get(k) for k in before}, before)
        cli = self.tmp / "npm-cli.js"
        cli.write_text("")
        with mock.patch.object(nbmain, "find_npm_cli", lambda tool="npm": cli), \
                mock.patch.object(nbmain, "run_file", return_value=0) as run_file:
            self.assertEqual(nbmain.run_npm("npm", ["--version"]), 0)   # no failure, no rewrite
        self.assertIsNone(run_file.call_args.kwargs["prelude"])

    def test_unix_old_runtime_info_is_system(self):
        self.platform(False)
        self.rt = types.SimpleNamespace(BUNDLED=False)
        make_tree(self.tmp / "tree", "node", with_dll=False)
        os.environ["NODE_SOURCE_DIR"] = str(self.tmp / "tree")
        self.assertIsNone(nbmain.find_node_exe())

    def test_unix_custom_tree_uses_its_node(self):
        self.platform(False)
        recorded = make_tree(self.tmp / "recorded", "node", with_dll=False).resolve()
        self.rt.NODE_ENV, self.rt.NODE_EXE = "custom", str(recorded)
        self.assertEqual(nbmain.find_node_exe(), recorded)
        local = make_tree(self.tmp / "local", "node", with_dll=False).resolve()
        os.environ["NODE_SOURCE_DIR"] = str(self.tmp / "local")
        self.assertEqual(nbmain.find_node_exe(), local)
        got = nbmain.prepare_npm_env(["install"])
        self.assertEqual(got, local)
        self.assertEqual(os.environ["NODE"], str(local))
        self.assertEqual(os.environ["PATH"].split(os.pathsep)[0], str(local.parent))

    def test_unix_custom_tree_without_node_leaves_env_alone(self):
        self.platform(False)
        self.rt.NODE_ENV, self.rt.NODE_EXE = "custom", None
        before = os.environ.get("PATH")
        self.assertIsNone(nbmain.prepare_npm_env(["install"]))
        self.assertEqual(os.environ.get("PATH"), before)
        self.assertNotIn("NODE", os.environ)


@unittest.skipUnless(IS_WIN, "Windows npm lifecycle / node-gyp")
@unittest.skipUnless(nbmain.find_npm_cli("npm"), "npm-cli.js not found")
@unittest.skipUnless(nodebridge.node_exe(), "no real node.exe (local tree or bundled)")
class NpmLifecycleRealNodeTest(unittest.TestCase):
    """npm install of a tiny N-API addon: lifecycle scripts and node-gyp run nodebridge.node_exe()
    even with a broken node first on PATH; the addon loads in the bridge."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_realnode_"))
        self.poison = self.tmp / "poison"
        self.poison.mkdir()
        (self.poison / "node.cmd").write_text("@echo off\r\necho POISON-NODE\r\nexit /b 99\r\n")
        (self.poison / "node.exe").write_bytes(b"not an exe")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_lifecycle_and_node_gyp_use_real_node(self):
        exe = Path(nodebridge.node_exe())
        # Native builds need a Node SDK for node-gyp (bundled nodebridge/node/ or
        # NODEBRIDGE_NODE_DIR). Without one (in-place dev build) only check that node-gyp is
        # started by the right node.
        sdk = nodebridge.node_dir()
        gyp = "node-gyp rebuild" if sdk else "node-gyp --version"
        proj = self.tmp / "proj"
        proj.mkdir()
        marker = proj / "lifecycle.json"
        (proj / "mark.js").write_text(textwrap.dedent("""
            const fs = require('fs');
            fs.writeFileSync(process.argv[2], JSON.stringify({v: process.version,
              exec: process.execPath, NODE: process.env.NODE}));
        """), encoding="utf-8")
        (proj / "package.json").write_text(json.dumps({
            "name": "nb-realnode-lifecycle", "version": "1.0.0",
            "scripts": {"install": f'node mark.js "{marker.as_posix()}" && {gyp}'},
        }), encoding="utf-8")
        (proj / "binding.gyp").write_text('{ "targets": [ { "target_name": "hello", '
                                          '"sources": [ "hello.c" ] } ] }', encoding="utf-8")
        (proj / "hello.c").write_text(textwrap.dedent("""
            #include <node_api.h>
            static napi_value Hello(napi_env env, napi_callback_info info) {
              napi_value s; napi_create_string_utf8(env, "hello from addon", NAPI_AUTO_LENGTH, &s);
              return s;
            }
            static napi_value Init(napi_env env, napi_value exports) {
              napi_value f;
              napi_create_function(env, "hello", NAPI_AUTO_LENGTH, Hello, NULL, &f);
              napi_set_named_property(env, exports, "hello", f);
              return exports;
            }
            NAPI_MODULE(hello, Init)
        """), encoding="utf-8")
        env = load_nodebridge.subprocess_env()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PATH"] = str(self.poison) + os.pathsep + env.get("PATH", "")
        env["npm_config_cache"] = str(self.tmp / "npm-cache")
        env.pop("NODE", None)

        def run(*a):
            return subprocess.run([sys.executable, "-m", "nodebridge", *a], cwd=proj, env=env,
                                  capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=900)
        r = run("npm", "install", "--foreground-scripts")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("POISON", r.stdout + r.stderr)
        d = json.loads(marker.read_text(encoding="utf-8"))
        self.assertEqual(os.path.normcase(d["exec"]), os.path.normcase(str(exe)))
        self.assertEqual(os.path.normcase(d["NODE"]), os.path.normcase(str(exe)))
        real_v = subprocess.run([str(exe), "-v"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(d["v"], real_v)
        if not sdk:
            return
        addon = proj / "build" / "Release" / "hello.node"
        self.assertTrue(addon.is_file(), r.stdout + r.stderr)
        use = proj / "use_addon.js"
        use.write_text(f"console.log(require({json.dumps(addon.as_posix())}).hello());\n",
                       encoding="utf-8")
        u = run(str(use))
        self.assertEqual((u.returncode, u.stdout.strip()), (0, "hello from addon"), u.stderr)


if __name__ == "__main__":
    unittest.main()
