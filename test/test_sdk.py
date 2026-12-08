"""`python -m nodebridge.sdk` / nodebridge.sdk and the SDK that setup.py generates from a Node.js tree.

    python test/test_sdk.py -v

Everything runs on fake trees in temporary directories (nothing is written into src/nodebridge/ or
build/). The tests that execute setup.py's ship_tree_sdk() and look at real import libraries are
Windows only; the rest (import-library parsing, CLI output, staleness) is platform independent.
The last class checks the SDK of the package that is actually installed / built in place.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import textwrap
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

import nodebridge  # noqa: E402
from nodebridge import __main__ as nbmain  # noqa: E402
from nodebridge import sdk  # noqa: E402

IS_WIN = sys.platform == "win32"
LIBNODE_LIB = b"!<arch>\n/ 0 0\n\x00libnode.dll\x00 napi_create_function \x00libnode.dll\x00"
NODE_EXE_LIB = b"!<arch>\n/ 0 0\n\x00node.exe\x00 napi_create_function \x00node.exe\x00"
STATIC_LIB = b"!<arch>\nlibnode.obj/ 0 0 0 100644 12\n`\nMZ code only, no import members"

FAKE_INSTALL_PY = textwrap.dedent('''\
    import argparse, os
    ap = argparse.ArgumentParser()
    ap.add_argument("command")
    ap.add_argument("--dest-dir"); ap.add_argument("--prefix"); ap.add_argument("--silent", action="store_true")
    ap.add_argument("--headers-only", action="store_true", required=True)   # this fake needs the flag
    a = ap.parse_args()
    inc = os.path.join(a.dest_dir + a.prefix, "include", "node")
    os.makedirs(inc, exist_ok=True)
    for n in ("node.h", "node_api.h", "node_version.h", "v8.h", "uv.h", "common.gypi", "config.gypi"):
        open(os.path.join(inc, n), "w").write("// from install.py: " + n + "\\n")
''')


def make_tree(root: Path, install_py: bool = False, debug: bool = False, lib: bytes = LIBNODE_LIB) -> Path:
    """Fake Node.js source tree (shared build)."""
    (root / "src").mkdir(parents=True, exist_ok=True)
    for n in ("node.h", "node_api.h", "js_native_api.h", "js_native_api_types.h", "node_api_types.h",
              "node_buffer.h", "node_object_wrap.h"):
        (root / "src" / n).write_text(f"// tree {n}\n")
    (root / "src" / "node_version.h").write_text("#define NODE_MAJOR_VERSION 24\n")
    for sub, name in (("deps/v8/include", "v8.h"), ("deps/uv/include", "uv.h")):
        (root / sub).mkdir(parents=True, exist_ok=True)
        (root / sub / name).write_text(f"// tree {name}\n")
    (root / "common.gypi").write_text("{}\n")
    (root / "config.gypi").write_text("{'variables': {}}\n")
    out = root / "out" / "Release"
    out.mkdir(parents=True, exist_ok=True)
    (out / "libnode.dll").write_bytes(b"dll")
    (out / "libnode.lib").write_bytes(lib)
    (out / "node.lib").write_bytes(NODE_EXE_LIB)            # node.exe's import library: must never be used
    if debug:
        (root / "out" / "Debug").mkdir(parents=True, exist_ok=True)
        (root / "out" / "Debug" / "libnode.lib").write_bytes(LIBNODE_LIB + b"debug")
    if install_py:
        (root / "tools").mkdir(exist_ok=True)
        (root / "tools" / "install.py").write_text(FAKE_INSTALL_PY)
    return root


def make_sdk(d: Path, lib: bytes = LIBNODE_LIB, gypi: bool = True) -> Path:
    inc = d / "include" / "node"
    inc.mkdir(parents=True, exist_ok=True)
    for n in sdk.REQUIRED_HEADERS:
        (inc / n).write_text(f"// {n}\n")
    if gypi:
        for n in sdk.GYPI_FILES:
            (inc / n).write_text("{}\n")
    (d / "Release").mkdir(exist_ok=True)
    (d / "Release" / "node.lib").write_bytes(lib)
    return d


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = sdk._main(list(argv))
        except SystemExit as e:                  # argparse errors
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


class ImportLibTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_sdk_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def lib(self, data: bytes) -> Path:
        p = self.tmp / "x.lib"
        p.write_bytes(data)
        return p

    def test_libnode_import_library_is_accepted(self):
        self.assertEqual(sdk.import_lib_targets(self.lib(LIBNODE_LIB)), {"libnode.dll"})
        self.assertIsNone(sdk.libnode_lib_problem(self.lib(LIBNODE_LIB)))

    def test_node_exe_import_library_is_rejected(self):
        self.assertEqual(sdk.import_lib_targets(self.lib(NODE_EXE_LIB)), {"node.exe"})
        msg = sdk.libnode_lib_problem(self.lib(NODE_EXE_LIB))
        self.assertIn("node.exe", msg)
        self.assertIn("libnode.dll", msg)

    def test_mixed_and_static_libraries_are_rejected(self):
        self.assertIsNotNone(sdk.libnode_lib_problem(self.lib(LIBNODE_LIB + b"\x00node.exe\x00")))
        self.assertIn("static", sdk.libnode_lib_problem(self.lib(STATIC_LIB)))
        self.assertIn("cannot read", sdk.libnode_lib_problem(self.tmp / "missing.lib"))

    @unittest.skipUnless(IS_WIN, "Windows only")
    def test_real_tree_libraries_if_present(self):
        tree = os.environ.get("NODE_SOURCE_DIR") or str(Path.home() / "node24")
        out = Path(tree) / "out" / "Release"
        if not (out / "libnode.lib").is_file() or not (out / "node.lib").is_file():
            self.skipTest("no Node.js source tree with out/Release/{libnode,node}.lib")
        self.assertEqual(sdk.import_lib_targets(out / "libnode.lib"), {"libnode.dll"})
        self.assertEqual(sdk.import_lib_targets(out / "node.lib"), {"node.exe"})


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_sdk_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        p = mock.patch.object(sdk, "_rt", None)             # no recorded tree: only layout checks
        p.start()
        self.addCleanup(p.stop)

    def test_complete_sdk_has_no_problems(self):
        self.assertEqual(sdk.check(make_sdk(self.tmp / "sdk")), [])

    def test_missing_headers_and_gypi_are_reported(self):
        d = make_sdk(self.tmp / "sdk", gypi=False)
        (d / "include" / "node" / "node.h").unlink()
        text = "\n".join(sdk.check(d))
        self.assertIn("node.h", text)
        self.assertIn("common.gypi", text)
        self.assertIn("config.gypi", text)

    @unittest.skipUnless(IS_WIN, "Release/node.lib is a Windows import library")
    def test_node_lib_must_target_libnode_dll(self):
        d = make_sdk(self.tmp / "sdk", lib=NODE_EXE_LIB)
        probs = sdk.check(d)
        self.assertEqual(len(probs), 1)
        self.assertIn("node.exe", probs[0])
        (d / "Release" / "node.lib").unlink()
        self.assertIn("missing", "\n".join(sdk.check(d)))

    @unittest.skipUnless(IS_WIN, "Release/node.lib is a Windows import library")
    def test_debug_node_lib_is_checked_too(self):
        d = make_sdk(self.tmp / "sdk")
        (d / "Debug").mkdir()
        (d / "Debug" / "node.lib").write_bytes(NODE_EXE_LIB)
        self.assertEqual(len(sdk.check(d)), 1)

    def test_not_a_directory(self):
        self.assertIn("not a directory", sdk.check(self.tmp / "nope")[0])


class StaleTest(unittest.TestCase):
    """The package SDK was built from a tree; the tree's libnode.lib / node_version.h change later."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_sdk_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tree = make_tree(self.tmp / "tree")
        self.pkg = self.tmp / "pkg"
        self.sdk_dir = make_sdk(self.pkg / "node")
        (self.sdk_dir / "include" / "node" / "node_version.h").write_bytes(
            (self.tree / "src" / "node_version.h").read_bytes())
        self.rt = types.SimpleNamespace(
            SDK_DIR="node", SDK_SOURCE="tree", SDK_TREE=str(self.tree), SDK_HEADERS="install.py",
            SDK_TREE_LIBNODE_LIB=str(self.tree / "out" / "Release" / "libnode.lib"),
            SDK_NODE_LIB_SHA256=sdk.sha256_file(self.sdk_dir / "Release" / "node.lib"))
        for p in (mock.patch.object(sdk, "_rt", self.rt), mock.patch.object(sdk, "_pkg_dir", lambda: self.pkg)):
            p.start()
            self.addCleanup(p.stop)

    def test_fresh_sdk(self):
        self.assertEqual(sdk.stale_problems(), [])
        self.assertEqual(sdk.stale_problems(self.sdk_dir), [])
        self.assertEqual([p for p in sdk.check(self.sdk_dir) if "node.exe" not in p], [])

    def test_tree_libnode_lib_changed(self):
        (self.tree / "out" / "Release" / "libnode.lib").write_bytes(LIBNODE_LIB + b" rebuilt")
        probs = sdk.stale_problems()
        self.assertEqual(len(probs), 1)
        self.assertIn("stale SDK", probs[0])
        self.assertIn("libnode.lib", probs[0])
        self.assertTrue(any("stale" in p for p in sdk.check(self.sdk_dir)))

    def test_tree_node_version_changed(self):
        (self.tree / "src" / "node_version.h").write_text("#define NODE_MAJOR_VERSION 26\n")
        self.assertIn("node_version.h", "\n".join(sdk.stale_problems()))

    def test_sdk_node_lib_modified_or_tree_gone(self):
        (self.sdk_dir / "Release" / "node.lib").write_bytes(NODE_EXE_LIB)
        self.assertIn("modified", "\n".join(sdk.stale_problems()))
        shutil.rmtree(self.tree / "out")
        self.assertIn("no longer exists", "\n".join(sdk.stale_problems()))

    def test_other_directories_and_download_sdks_are_never_stale(self):
        (self.tree / "out" / "Release" / "libnode.lib").write_bytes(b"changed")
        self.assertEqual(sdk.stale_problems(self.tmp / "elsewhere"), [])
        self.rt.SDK_SOURCE = "download"
        self.assertEqual(sdk.stale_problems(), [])

    def test_get_nodedir_warns_when_stale(self):
        (self.tree / "out" / "Release" / "libnode.lib").write_bytes(b"changed")
        with mock.patch.object(nodebridge, "node_dir", lambda: str(self.sdk_dir)), \
                self.assertWarns(RuntimeWarning):
            self.assertEqual(sdk.get_nodedir(), str(self.sdk_dir))
        with mock.patch.object(nodebridge, "node_dir", lambda: str(self.sdk_dir)):
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                sdk.get_nodedir(warn=False)


class NodeDirPrefersBuiltSdkTest(unittest.TestCase):
    """nodebridge.node_dir(): the SDK built into the package beats the cache SDK, unless it is stale."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_sdk_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tree = make_tree(self.tmp / "tree")
        self.pkg = self.tmp / "pkg"
        self.sdk_dir = make_sdk(self.pkg / "node")
        (self.sdk_dir / "include" / "node" / "node_version.h").write_bytes(
            (self.tree / "src" / "node_version.h").read_bytes())
        self.rt = types.SimpleNamespace(
            SDK_DIR="node", SDK_SOURCE="tree", SDK_TREE=str(self.tree),
            SDK_TREE_LIBNODE_LIB=str(self.tree / "out" / "Release" / "libnode.lib"),
            SDK_NODE_LIB_SHA256=sdk.sha256_file(self.sdk_dir / "Release" / "node.lib"))
        saved = {k: os.environ.pop(k, None) for k in ("NODEBRIDGE_NODE_DIR",)}
        self.addCleanup(lambda: [os.environ.__setitem__(k, v) for k, v in saved.items() if v is not None])
        os.environ["NODEBRIDGE_SDK_CACHE"] = str(self.tmp / "cache")
        self.addCleanup(os.environ.pop, "NODEBRIDGE_SDK_CACHE", None)
        for p in (mock.patch.object(sdk, "_rt", self.rt), mock.patch.object(sdk, "_pkg_dir", lambda: self.pkg),
                  mock.patch.object(nodebridge, "_rt", self.rt), mock.patch.object(nodebridge, "_here", self.pkg),
                  mock.patch.object(nbmain, "node_exe_source",
                                    lambda: (self.tree / "out" / "Release" / "node.exe", self.tree))):
            p.start()
            self.addCleanup(p.stop)

    def test_fresh_built_sdk_is_used(self):
        self.assertEqual(Path(nodebridge.node_dir()), self.sdk_dir)

    def test_stale_built_sdk_falls_back_to_the_cache_sdk(self):
        (self.tree / "out" / "Release" / "libnode.lib").write_bytes(LIBNODE_LIB + b" rebuilt")
        d = Path(nodebridge.node_dir())
        self.assertNotEqual(d, self.sdk_dir)
        self.assertTrue(str(d).startswith(str(self.tmp / "cache")))

    def test_other_tree_uses_the_cache_sdk(self):
        other = make_tree(self.tmp / "other")
        with mock.patch.object(nbmain, "node_exe_source", lambda: (other / "out" / "Release" / "node.exe", other)):
            d = Path(nodebridge.node_dir())
        self.assertNotEqual(d, self.sdk_dir)

    def test_download_sdk_is_not_special_cased(self):
        self.rt.SDK_SOURCE = "download"
        self.assertNotEqual(Path(nodebridge.node_dir()), self.sdk_dir)


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_sdk_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.d = make_sdk(self.tmp / "sdk")
        for p in (mock.patch.object(nodebridge, "node_dir", lambda: str(self.d)),
                  mock.patch.object(sdk, "_rt", None)):
            p.start()
            self.addCleanup(p.stop)

    def test_print_nodedir(self):
        rc, out, _ = run_cli("--print-nodedir")
        self.assertEqual((rc, out.strip()), (0, str(self.d.resolve())))

    def test_env_plain_and_per_shell(self):
        d = str(self.d.resolve())
        self.assertEqual(run_cli("--env")[1].strip(), f"npm_config_nodedir={d}")
        self.assertEqual(run_cli("--env", "--shell", "powershell")[1].strip(), f"$env:npm_config_nodedir = '{d}'")
        self.assertEqual(run_cli("--env", "--shell", "cmd")[1].strip(), f'set "npm_config_nodedir={d}"')
        self.assertEqual(run_cli("--env", "--shell", "bash")[1].strip(),
                         f"export npm_config_nodedir='{d.replace(chr(92), '/')}'")

    def test_shell_quoting(self):
        self.assertEqual(sdk.format_env("C:\\it's", "powershell"), "$env:npm_config_nodedir = 'C:\\it''s'")
        self.assertEqual(sdk.format_env("/it's", "bash"), "export npm_config_nodedir='/it'\\''s'")
        with self.assertRaises(ValueError):
            sdk.format_env("x", "fish")

    def test_shell_requires_env(self):
        rc, _, err = run_cli("--shell", "bash")
        self.assertEqual(rc, 2)
        self.assertIn("--env", err)

    def test_check_ok_and_failing(self):
        rc, out, err = run_cli("--check")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("OK", out)
        (self.d / "include" / "node" / "node.h").unlink()
        rc, out, err = run_cli("--check")
        self.assertEqual(rc, 1)
        self.assertIn("PROBLEM", err)
        self.assertIn("node.h", err)

    @unittest.skipUnless(IS_WIN, "Release/node.lib is a Windows import library")
    def test_check_fails_when_node_lib_targets_node_exe(self):
        (self.d / "Release" / "node.lib").write_bytes(NODE_EXE_LIB)
        rc, _, err = run_cli("--check")
        self.assertEqual(rc, 1)
        self.assertIn("node.exe", err)

    def test_no_sdk(self):
        with mock.patch.object(nodebridge, "node_dir", lambda: None):
            for argv in (["--print-nodedir"], ["--env"], ["--check"]):
                rc, out, err = run_cli(*argv)
                self.assertEqual((rc, out), (1, "") if argv != ["--check"] else (1, "nodedir: None\n"))
                self.assertTrue(err)

    def test_python_api(self):
        self.assertEqual(sdk.npm_env(), {"npm_config_nodedir": str(self.d)})
        self.assertEqual(sdk.get_nodedir(), str(self.d))
        self.assertEqual(sdk.npm_env(self.tmp), {"npm_config_nodedir": str(self.tmp)})
        with mock.patch.object(nodebridge, "node_dir", lambda: None):
            self.assertEqual(sdk.npm_env(), {})

    def test_module_runs_with_dash_m(self):
        import subprocess
        env = dict(os.environ, PYTHONPATH=str(load_nodebridge.package_root()))
        r = subprocess.run([sys.executable, "-m", "nodebridge.sdk", "--help"], capture_output=True, text=True,
                           env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--print-nodedir", r.stdout)


def _load_setup():
    import setuptools
    spec = importlib.util.spec_from_file_location("nb_setup_sdk_under_test", ROOT / "setup.py")
    mod = importlib.util.module_from_spec(spec)
    cwd = os.getcwd()
    os.chdir(ROOT)
    try:
        with mock.patch.object(setuptools, "setup"):
            spec.loader.exec_module(mod)
    finally:
        os.chdir(cwd)
    return mod


@unittest.skipUnless(IS_WIN, "setup.py generates the tree SDK on Windows only")
class ShipTreeSdkTest(unittest.TestCase):
    """setup.py ship_tree_sdk(): layout, copy semantics, validation, regeneration."""

    @classmethod
    def setUpClass(cls):
        cls.setup = _load_setup()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_sdk_ship_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dest = self.tmp / "pkg"
        self.dest.mkdir()
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for k in (self.setup.SDK_VALIDATE_ENV, self.setup.NODE_SDK_ENV):
            os.environ.pop(k, None)
        p = mock.patch.object(self.setup, "ROOT", self.tmp / "repo")        # header cache + marker
        p.start()
        self.addCleanup(p.stop)

    def ship(self, tree: Path, library=None):
        node = types.SimpleNamespace(kind="shared", library=str(library or tree / "out" / "Release" / "libnode.lib"),
                                     node_version="24.0.0")
        return self.setup.ship_tree_sdk(self.dest, node, tree)

    def test_layout_matches_the_wheel_sdk(self):
        tree = make_tree(self.tmp / "tree", install_py=True, debug=True)
        rec = self.ship(tree)
        sdk_dir = self.dest / "node"
        self.assertEqual(rec["SDK_DIR"], "node")
        self.assertEqual(rec["SDK_SOURCE"], "tree")
        self.assertEqual(rec["SDK_HEADERS"], "install.py")
        self.assertEqual(rec["SDK_TREE"], str(tree))
        self.assertEqual(rec["SDK_TREE_LIBNODE_LIB"], str(tree / "out" / "Release" / "libnode.lib"))
        for n in ("node.h", "node_version.h", "v8.h", "uv.h", "common.gypi", "config.gypi"):
            self.assertIn("from install.py", (sdk_dir / "include" / "node" / n).read_text(), n)
        self.assertEqual(sdk.check(sdk_dir), [])
        self.assertFalse((sdk_dir / "node_modules").exists())

    def test_node_lib_is_a_copy_of_libnode_lib_never_node_exe_lib(self):
        tree = make_tree(self.tmp / "tree", install_py=True, debug=True)
        rec = self.ship(tree)
        sdk_dir = self.dest / "node"
        rel, dbg = sdk_dir / "Release" / "node.lib", sdk_dir / "Debug" / "node.lib"
        self.assertEqual(rel.read_bytes(), LIBNODE_LIB)
        self.assertEqual(dbg.read_bytes(), LIBNODE_LIB + b"debug")
        self.assertNotEqual(rel.read_bytes(), (tree / "out" / "Release" / "node.lib").read_bytes())
        for copy, src in ((rel, tree / "out" / "Release" / "libnode.lib"), (dbg, tree / "out" / "Debug" / "libnode.lib")):
            self.assertFalse(os.path.samefile(copy, src), "must be a copy, not a link")
            self.assertEqual(os.stat(copy).st_nlink, 1)
        self.assertEqual(rec["SDK_NODE_LIB_SHA256"], sdk.sha256_file(rel))

    def test_fallback_copy_when_install_py_is_missing_or_has_no_headers_only(self):
        tree = make_tree(self.tmp / "tree")                         # no tools/install.py
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rec = self.ship(tree)
        self.assertEqual(rec["SDK_HEADERS"], "copy")
        self.assertIn("warning", out.getvalue())
        self.assertEqual(sdk.check(self.dest / "node"), [])
        # an install.py of an old Node.js: no --headers-only
        shutil.rmtree(self.dest / "node")
        shutil.rmtree(self.tmp / "repo", ignore_errors=True)
        (tree / "tools").mkdir()
        (tree / "tools" / "install.py").write_text("print('old install.py: install <dest> <prefix>')\n")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.ship(tree)["SDK_HEADERS"], "copy")

    def test_failing_install_py_falls_back_with_warning(self):
        tree = make_tree(self.tmp / "tree", install_py=True)
        (tree / "tools" / "install.py").write_text("import sys\n# --headers-only\nsys.exit(3)\n")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rec = self.ship(tree)
        self.assertEqual(rec["SDK_HEADERS"], "copy")
        self.assertIn("failed", out.getvalue())

    def test_node_lib_that_targets_node_exe_fails_the_build(self):
        tree = make_tree(self.tmp / "tree", install_py=True, lib=NODE_EXE_LIB)
        with self.assertRaises(SystemExit) as cm:
            self.ship(tree)
        self.assertIn("node.exe", str(cm.exception))
        self.assertIn(self.setup.SDK_VALIDATE_ENV, str(cm.exception))
        self.assertFalse((self.dest / "node").exists())             # nothing was touched

    def test_validation_opt_out_only_warns(self):
        tree = make_tree(self.tmp / "tree", install_py=True, lib=STATIC_LIB)
        os.environ[self.setup.SDK_VALIDATE_ENV] = "0"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rec = self.ship(tree)
        self.assertIn("warning", out.getvalue())
        self.assertTrue((self.dest / "node" / "Release" / "node.lib").is_file())
        self.assertEqual(rec["SDK_SOURCE"], "tree")

    def test_up_to_date_is_not_regenerated_but_changes_are(self):
        tree = make_tree(self.tmp / "tree", install_py=True)
        rec1 = self.ship(tree)
        with mock.patch.object(self.setup, "_tree_headers", side_effect=AssertionError("regenerated")), \
                mock.patch.object(self.setup.shutil, "rmtree", side_effect=AssertionError("rebuilt")):
            rec2 = self.ship(tree)
        self.assertEqual(rec1, rec2)
        # libnode.lib rebuilt -> new copy + hash
        (tree / "out" / "Release" / "libnode.lib").write_bytes(LIBNODE_LIB + b" rebuilt")
        rec3 = self.ship(tree)
        self.assertNotEqual(rec3["SDK_NODE_LIB_SHA256"], rec1["SDK_NODE_LIB_SHA256"])
        self.assertEqual((self.dest / "node" / "Release" / "node.lib").read_bytes(), LIBNODE_LIB + b" rebuilt")
        # node_version.h changed -> headers regenerated
        (tree / "src" / "node_version.h").write_text("#define NODE_MAJOR_VERSION 25\n")
        with mock.patch.object(self.setup, "_tree_headers", wraps=self.setup._tree_headers) as m:
            self.ship(tree)
        m.assert_called_once()

    def test_tampered_sdk_node_lib_is_restored(self):
        tree = make_tree(self.tmp / "tree", install_py=True)
        self.ship(tree)
        (self.dest / "node" / "Release" / "node.lib").write_bytes(NODE_EXE_LIB)
        self.ship(tree)
        self.assertEqual((self.dest / "node" / "Release" / "node.lib").read_bytes(), LIBNODE_LIB)

    def test_missing_libnode_lib_ships_nothing(self):
        tree = make_tree(self.tmp / "tree", install_py=True)
        (tree / "out" / "Release" / "libnode.lib").unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(self.ship(tree))
        self.assertFalse((self.dest / "node").exists())

    def test_wanted_only_for_link_mode_on_a_custom_tree(self):
        node = types.SimpleNamespace(kind="shared")
        tree = self.tmp / "tree"
        with mock.patch.object(self.setup, "bundle_runtime", return_value=False):
            self.assertTrue(self.setup.tree_sdk_wanted(node, "custom", tree))
            self.assertFalse(self.setup.tree_sdk_wanted(node, "prebuilt", tree))
            self.assertFalse(self.setup.tree_sdk_wanted(node, "custom", None))
            self.assertFalse(self.setup.tree_sdk_wanted(types.SimpleNamespace(kind="static"), "custom", tree))
            os.environ[self.setup.NODE_SDK_ENV] = "0"
            self.assertFalse(self.setup.tree_sdk_wanted(node, "custom", tree))
        with mock.patch.object(self.setup, "bundle_runtime", return_value=True):
            os.environ.pop(self.setup.NODE_SDK_ENV)
            self.assertFalse(self.setup.tree_sdk_wanted(node, "custom", tree))


@unittest.skipUnless(IS_WIN, "Windows only")
class InstalledPackageSdkTest(unittest.TestCase):
    """The SDK of the nodebridge that is installed / built in place (if it has one)."""

    def setUp(self):
        if getattr(nodebridge, "_rt", None) is None or not getattr(nodebridge._rt, "SDK_DIR", None):
            self.skipTest("this nodebridge build ships no SDK (SDK_DIR in _node_runtime.py)")
        self.pkg_sdk = Path(nodebridge.__file__).resolve().parent / nodebridge._rt.SDK_DIR

    def test_package_sdk_is_valid_and_node_lib_targets_libnode_dll(self):
        self.assertEqual(sdk.check(self.pkg_sdk), [])
        self.assertEqual(sdk.import_lib_targets(self.pkg_sdk / "Release" / "node.lib"), {"libnode.dll"})
        self.assertEqual(sdk.sha256_file(self.pkg_sdk / "Release" / "node.lib"), nodebridge._rt.SDK_NODE_LIB_SHA256)

    def test_cli_nodedir_is_usable_by_node_gyp(self):
        d = Path(sdk.get_nodedir())
        self.assertTrue((d / "include" / "node" / "node.h").is_file())
        self.assertEqual(sdk.npm_env(), {"npm_config_nodedir": str(d)})


if __name__ == "__main__":
    unittest.main()
