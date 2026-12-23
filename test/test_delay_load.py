"""Windows delay-load support for native addons: the SDK common.gypi overlay (Layer 1) and the
patched copy of an old node-gyp (Layer 2).

    python test/test_delay_load.py -v
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import load_nodebridge
load_nodebridge.ensure_import()

from nodebridge import _delay_load as dl  # noqa: E402
from nodebridge import __main__ as nbmain  # noqa: E402

WIN = sys.platform == "win32"

OLD_HOOK = """\
static FARPROC WINAPI load_exe_hook(unsigned int event, DelayLoadInfo* info) {
  HMODULE m;
  if (event != dliNotePreLoadLibrary) return NULL;
  if (_stricmp(info->szDll, HOST_BINARY) != 0) return NULL;
  m = GetModuleHandle(NULL);
  return (FARPROC) m;
}
"""
HOOK_111 = OLD_HOOK.replace("  m = GetModuleHandle(NULL);",
                            '  m = GetModuleHandle("libnode.dll");\n  if (m == NULL) m = GetModuleHandle(NULL);')
HOOK_112 = OLD_HOOK.replace("  m = GetModuleHandle(NULL);",
                            '  m = GetModuleHandle(TEXT("libnode.dll"));\n  if (m == NULL) m = GetModuleHandle(NULL);')

NODE_COMMON = "{\n  'variables': { 'node_engine%': 'v8' },\n}\n"


def make_sdk(root: Path) -> Path:
    inc = root / "include" / "node"
    inc.mkdir(parents=True)
    (inc / "node.h").write_text("// node.h\n")
    (inc / "common.gypi").write_text(NODE_COMMON)
    (inc / "config.gypi").write_text("{}\n")
    (root / "Release").mkdir()
    (root / "Release" / "node.lib").write_bytes(b"lib")
    return root


class OverlayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_dl_"))
        self.sdk = make_sdk(self.tmp / "sdk")
        self.inc = self.sdk / "include" / "node"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_overlay_preserves_node_common_gypi(self):
        self.assertTrue(dl.apply_overlay(self.sdk))
        self.assertEqual((self.inc / "common.node.gypi").read_text(), NODE_COMMON)
        wrapper = (self.inc / "common.gypi").read_text()
        self.assertTrue(dl.is_wrapper(wrapper))
        self.assertIn("'common.node.gypi'", wrapper)
        self.assertIn("'nodebridge_delay_load.gypi'", wrapper)
        self.assertEqual((self.inc / dl.DELAY_LOAD_GYPI).read_text(), dl.DELAY_LOAD_GYPI_TEXT)
        self.assertEqual((self.inc / dl.DELAY_LOAD_HOOK).read_text(), dl.HOOK_CC)
        self.assertTrue(dl.overlay_current(self.sdk))

    def test_overlay_is_idempotent(self):
        dl.apply_overlay(self.sdk)
        before = {p.name: p.read_bytes() for p in self.inc.iterdir()}
        self.assertFalse(dl.apply_overlay(self.sdk))
        self.assertFalse(dl.apply_overlay(self.sdk))
        self.assertEqual({p.name: p.read_bytes() for p in self.inc.iterdir()}, before)
        self.assertEqual((self.inc / "common.node.gypi").read_text(), NODE_COMMON)

    def test_overlay_replaces_hard_link_not_target(self):
        tree_common = self.tmp / "tree_common.gypi"
        tree_common.write_text(NODE_COMMON)
        (self.inc / "common.gypi").unlink()
        try:
            os.link(tree_common, self.inc / "common.gypi")
        except OSError:
            self.skipTest("hard links not supported")
        dl.apply_overlay(self.sdk)
        self.assertEqual(tree_common.read_text(), NODE_COMMON)
        self.assertEqual((self.inc / "common.node.gypi").read_text(), NODE_COMMON)
        self.assertTrue(dl.is_wrapper((self.inc / "common.gypi").read_text()))

    def test_new_upstream_common_gypi_is_preserved_again(self):
        dl.apply_overlay(self.sdk)
        newer = NODE_COMMON.replace("'v8'", "'v8-new'")
        (self.inc / "common.gypi").write_text(newer)      # SDK regenerated from a newer Node
        dl.apply_overlay(self.sdk)
        self.assertEqual((self.inc / "common.node.gypi").read_text(), newer)
        self.assertTrue(dl.overlay_current(self.sdk))

    def test_no_common_gypi_is_noop(self):
        (self.inc / "common.gypi").unlink()
        self.assertFalse(dl.apply_overlay(self.sdk))
        self.assertFalse((self.inc / dl.DELAY_LOAD_HOOK).exists())

    def test_gypi_contents(self):
        g = dl.DELAY_LOAD_GYPI_TEXT
        self.assertIn("'nodebridge_delay_load': 'true'", g)
        self.assertIn("_nodebridge_delay_load==\"true\"", g)          # per-target opt-out
        self.assertIn("_type==\"loadable_module\"", g)
        self.assertIn("'sources/'", g)
        self.assertIn("win_delay_load_hook", g)
        self.assertIn("'DelayLoadDLLs': [ 'libnode.dll', 'node.dll', 'node.exe' ]", g)
        self.assertIn("/ignore:4199", g)
        self.assertIn("OS==\"win\"", g)
        import ast
        ast.literal_eval(g[g.index("{"):])
        w = dl.WRAPPER_COMMON_GYPI
        ast.literal_eval(w[w.index("{"):])

    def test_hook_contents(self):
        h = dl.HOOK_CC
        self.assertIn(dl.HOOK_MARKER, h)
        self.assertIn('GetModuleHandleW(L"libnode.dll")', h)
        self.assertIn('GetModuleHandleW(L"node.dll")', h)
        self.assertIn("GetModuleHandleW(NULL)", h)
        self.assertLess(h.index('GetModuleHandleW(L"libnode.dll")'), h.index('GetModuleHandleW(L"node.dll")'))
        self.assertLess(h.index('GetModuleHandleW(L"node.dll")'), h.index("GetModuleHandleW(NULL)"))
        self.assertIn("HOST_BINARY", h)
        self.assertEqual(dl.classify_hook(h), "nodebridge")

    @unittest.skipUnless(WIN, "Windows")
    def test_runtime_overlay_copy_when_not_writable(self):
        cache = self.tmp / "cache"
        real = dl._write_if_changed

        def deny_sdk(path, text):
            if self.sdk.resolve() in Path(path).resolve().parents:
                raise PermissionError("read-only")
            return real(path, text)

        with mock.patch.object(dl, "_write_if_changed", deny_sdk):
            out = dl.runtime_overlay_sdk(self.sdk, cache)
        self.assertNotEqual(Path(out).resolve(), self.sdk.resolve())
        self.assertTrue(dl.overlay_current(out))
        self.assertEqual((Path(out) / "Release" / "node.lib").read_bytes(), b"lib")
        self.assertEqual((self.inc / "common.gypi").read_text(), NODE_COMMON)   # original untouched
        with mock.patch.object(dl, "_write_if_changed", deny_sdk):
            self.assertEqual(dl.runtime_overlay_sdk(self.sdk, cache), out)       # reused


class ClassifyTest(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(dl.classify_hook(OLD_HOOK), "no-libnode")
        self.assertEqual(dl.classify_hook(HOOK_111), "unicode-unsafe")
        self.assertEqual(dl.classify_hook(HOOK_112), "no-node-dll")
        self.assertEqual(dl.classify_hook(None), "missing")
        both = HOOK_112.replace("m = GetModuleHandle(TEXT(\"libnode.dll\"));",
                                "m = GetModuleHandleW(L\"libnode.dll\");\n  if (!m) m = GetModuleHandleW(L\"node.dll\");")
        self.assertEqual(dl.classify_hook(both), "ok")
        for kind in ("no-libnode", "unicode-unsafe", "no-node-dll"):
            self.assertTrue(dl.hook_needs_patch(kind))
        for kind in ("ok", "nodebridge", "missing"):
            self.assertFalse(dl.hook_needs_patch(kind))


def make_npm(root: Path, hook: str) -> Path:
    """<root>/npm with node_modules/node-gyp and a hoisted dependency nopt."""
    npm = root / "npm"
    gyp = npm / "node_modules" / "node-gyp"
    (gyp / "bin").mkdir(parents=True)
    (gyp / "src").mkdir()
    (npm / "bin").mkdir()
    (npm / "bin" / "npm-cli.js").write_text("// npm\n")
    (gyp / "package.json").write_text('{ "name": "node-gyp", "version": "10.2.0" }')
    (gyp / "src" / "win_delay_load_hook.cc").write_text(hook)
    (gyp / "bin" / "node-gyp.js").write_text(
        "const nopt = require('nopt');\n"
        "const fs = require('fs');\n"
        "const path = require('path');\n"
        "console.log('nopt:' + typeof nopt + ' hook:' + "
        "(fs.readFileSync(path.join(__dirname, '..', 'src', 'win_delay_load_hook.cc'), 'utf8')"
        ".includes('nodebridge delay-load hook') ? 'nodebridge' : 'original'));\n")
    nopt = npm / "node_modules" / "nopt"
    nopt.mkdir()
    (nopt / "package.json").write_text('{ "name": "nopt", "version": "0.0.0", "main": "index.js" }')
    (nopt / "index.js").write_text("module.exports = {};\n")
    return npm


def _node() -> str | None:
    return shutil.which("node") or shutil.which("node.exe")


@unittest.skipUnless(WIN, "Windows")
class NodeGypFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_dl_gyp_"))
        self._saved = dict(os.environ)
        for k in list(os.environ):
            if k.lower() in ("npm_config_node_gyp", "nodebridge_patch_node_gyp"):
                del os.environ[k]
        os.environ["NODEBRIDGE_NODE_GYP_CACHE"] = str(self.tmp / "cache")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)
        # junctions must be unlinked before rmtree could descend into them
        cache = self.tmp / "cache"
        if cache.is_dir():
            for d in cache.iterdir():
                dl._remove_tree(d)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_old_hook_gets_patched_copy(self):
        npm = make_npm(self.tmp, OLD_HOOK)
        patched = nbmain._prepare_node_gyp(npm / "bin" / "npm-cli.js")
        self.assertIsNotNone(patched)
        self.assertEqual(os.environ.get("npm_config_node_gyp"), str(patched))
        self.assertEqual(Path(patched).read_text(), (npm / "node_modules" / "node-gyp" / "bin" / "node-gyp.js").read_text())
        hook = Path(patched).parent.parent / "src" / "win_delay_load_hook.cc"
        self.assertEqual(hook.read_text(), dl.HOOK_CC)
        # original untouched
        self.assertEqual((npm / "node_modules" / "node-gyp" / "src" / "win_delay_load_hook.cc").read_text(), OLD_HOOK)
        again = nbmain._prepare_node_gyp(npm / "bin" / "npm-cli.js")
        self.assertIsNone(again)            # npm_config_node_gyp now set: respected
        os.environ.pop("npm_config_node_gyp")
        self.assertEqual(nbmain._prepare_node_gyp(npm / "bin" / "npm-cli.js"), patched)   # cache reused

    def test_unicode_broken_hook_gets_patched_copy(self):
        npm = make_npm(self.tmp, HOOK_111)
        self.assertIsNotNone(nbmain._prepare_node_gyp(npm / "bin" / "npm-cli.js"))

    def test_user_node_gyp_is_respected(self):
        npm = make_npm(self.tmp, OLD_HOOK)
        os.environ["npm_config_node_gyp"] = r"C:\custom\node-gyp.js"
        self.assertIsNone(nbmain._prepare_node_gyp(npm / "bin" / "npm-cli.js"))
        self.assertEqual(os.environ["npm_config_node_gyp"], r"C:\custom\node-gyp.js")

    def test_disable_env(self):
        npm = make_npm(self.tmp, OLD_HOOK)
        os.environ["NODEBRIDGE_PATCH_NODE_GYP"] = "0"
        self.assertIsNone(nbmain._prepare_node_gyp(npm / "bin" / "npm-cli.js"))
        self.assertNotIn("npm_config_node_gyp", {k.lower() for k in os.environ})

    def test_nodebridge_hook_is_not_patched_again(self):
        npm = make_npm(self.tmp, dl.HOOK_CC)
        self.assertIsNone(nbmain._prepare_node_gyp(npm / "bin" / "npm-cli.js"))

    def test_patched_copy_resolves_hoisted_dependencies(self):
        node = _node()
        if not node:
            self.skipTest("node not found")
        npm = make_npm(self.tmp, OLD_HOOK)
        patched = nbmain._prepare_node_gyp(npm / "bin" / "npm-cli.js")
        self.assertIsNotNone(patched)
        r = subprocess.run([node, str(patched)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nopt:object hook:nodebridge", r.stdout)
        junction = Path(patched).parent.parent.parent / "node_modules"
        self.assertTrue(dl._is_junction(junction))
        # Removing the cache tree must unlink the junction without touching npm/node_modules.
        dl._remove_tree(junction.parent.parent)
        self.assertFalse(junction.exists())
        self.assertTrue((npm / "node_modules" / "nopt" / "index.js").is_file())


if __name__ == "__main__":
    unittest.main()
