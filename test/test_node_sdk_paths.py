"""Resolution of the Node SDK helpers (node_dir / include_dir / npm_path) and the npm
environment used by `python -m nodebridge npm|npx`.

    python test/test_node_sdk_paths.py -v

The bundled SDK (nodebridge/node/) is simulated by pointing the package-relative lookups at a
temporary directory, so nothing is written into src/nodebridge/.
"""
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import load_nodebridge
load_nodebridge.ensure_import()

import nodebridge  # noqa: E402
from nodebridge import __main__ as nbmain  # noqa: E402

_ENV_KEYS = ("NODEBRIDGE_NODE_DIR", "NODEBRIDGE_NPM_CLI", "NODE_DIR", "NODE_SOURCE_DIR",
             "npm_config_nodedir", "NPM_CONFIG_NODEDIR", "npm_package_config_node_gyp_nodedir",
             "PATH", "NODE", "npm_node_execpath", "NODEBRIDGE_NODE_EXE", "NODEBRIDGE_SDK_CACHE")


def make_tree(root: Path, exe: str = "node.exe") -> Path:
    """Fake Node.js source tree with a shared build: src/, deps/, out/Release/{exe, libs}."""
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "node.h").write_text("// tree node.h\n")
    (root / "src" / "node_version.h").write_text("// tree node_version.h\n")
    for sub, name in (("deps/v8/include", "v8.h"), ("deps/uv/include", "uv.h")):
        (root / sub).mkdir(parents=True, exist_ok=True)
        (root / sub / name).write_text(f"// tree {name}\n")
    (root / "common.gypi").write_text("{}\n")
    out = root / "out" / "Release"
    out.mkdir(parents=True, exist_ok=True)
    (out / exe).write_bytes(b"tree node exe")
    (out / "libnode.dll").write_bytes(b"tree dll")
    (out / "libnode.lib").write_bytes(b"libnode import lib")
    (out / "node.lib").write_bytes(b"node.exe import lib")
    return root


def make_sdk(root: Path, with_npm: bool = True) -> Path:
    (root / "include" / "node").mkdir(parents=True, exist_ok=True)
    (root / "include" / "node" / "node.h").write_text("// fake\n")
    (root / "Release").mkdir(exist_ok=True)
    (root / "Release" / "node.lib").write_bytes(b"fake")
    if with_npm:
        b = root / "node_modules" / "npm" / "bin"
        b.mkdir(parents=True, exist_ok=True)
        (b / "npm-cli.js").write_text("// fake npm\n")
        (b / "npx-cli.js").write_text("// fake npx\n")
    return root


class SdkPathsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_sdk_"))
        self.pkg = self.tmp / "pkg"            # simulated nodebridge package dir
        self.pkg.mkdir()
        self.bundled = self.pkg / "node"       # simulated wheel-bundled SDK
        self.local = make_sdk(self.tmp / "local_node")      # "local" Node.js install
        self.local_bin = self.tmp / "local_bin"
        self.local_bin.mkdir()
        for n in ("node.exe", "npm.cmd", "npm"):
            (self.local_bin / n).write_text("")
        lb = self.local_bin / "node_modules" / "npm" / "bin"
        lb.mkdir(parents=True)
        (lb / "npm-cli.js").write_text("// local npm\n")
        (lb / "npx-cli.js").write_text("// local npx\n")
        self._saved = {k: os.environ.get(k) for k in _ENV_KEYS}
        for k in _ENV_KEYS:
            if k != "PATH":             # saved and restored, not cleared
                os.environ.pop(k, None)
        self._patches = [
            mock.patch.object(nodebridge, "_here", self.pkg),
            mock.patch.object(nbmain, "_bundled_npm_dir", lambda: self.bundled / "node_modules" / "npm"),
            # no build-time tree and no bundled node.exe unless a test adds one
            mock.patch.object(nbmain, "_runtime_info", lambda: self.rt),
            mock.patch.object(nbmain, "_bundled_node_exe", lambda: self.pkg / "node.exe"),
            mock.patch.object(nbmain, "_is_win", lambda: True),
        ]
        self.rt = types.SimpleNamespace(NODE_ENV="prebuilt", NODE_EXE=None)
        os.environ["NODEBRIDGE_SDK_CACHE"] = str(self.tmp / "sdk-cache")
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
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def poison(self):
        """Ambient variables / PATH pointing at a local Node.js."""
        os.environ["NODE_DIR"] = str(self.local)
        os.environ["NODE_SOURCE_DIR"] = str(self.local)
        os.environ["npm_config_nodedir"] = str(self.local)
        os.environ["PATH"] = str(self.local_bin) + os.pathsep + os.environ.get("PATH", "")
        # make sure the "local" npm really is discoverable through NODE_DIR / PATH
        deps = self.local / "deps" / "npm" / "bin"
        deps.mkdir(parents=True, exist_ok=True)
        (deps / "npm-cli.js").write_text("// local deps npm\n")

    # -- helpers -----------------------------------------------------------------
    def test_bundled_wins_over_local_env_and_path(self):
        make_sdk(self.bundled)
        self.poison()
        self.assertEqual(Path(nodebridge.node_dir()), self.bundled)
        self.assertEqual(Path(nodebridge.include_dir()), self.bundled / "include" / "node")
        self.assertEqual(Path(nodebridge.npm_path()),
                         (self.bundled / "node_modules" / "npm" / "bin" / "npm-cli.js").resolve())
        self.assertEqual(nbmain.find_npm_cli("npx"),
                         (self.bundled / "node_modules" / "npm" / "bin" / "npx-cli.js").resolve())

    def test_explicit_nodebridge_overrides_win(self):
        make_sdk(self.bundled)
        other = make_sdk(self.tmp / "other_sdk")
        os.environ["NODEBRIDGE_NODE_DIR"] = str(other)
        self.assertEqual(Path(nodebridge.node_dir()), other.resolve())
        self.assertEqual(Path(nodebridge.npm_path()),
                         (other / "node_modules" / "npm" / "bin" / "npm-cli.js").resolve())
        cli = self.tmp / "custom" / "bin"
        cli.mkdir(parents=True)
        (cli / "npm-cli.js").write_text("")
        os.environ["NODEBRIDGE_NPM_CLI"] = str(cli / "npm-cli.js")
        self.assertEqual(Path(nodebridge.npm_path()), (cli / "npm-cli.js").resolve())

    def test_invalid_explicit_node_dir_falls_back_to_bundled(self):
        make_sdk(self.bundled)
        os.environ["NODEBRIDGE_NODE_DIR"] = str(self.tmp / "does_not_exist")
        self.assertEqual(Path(nodebridge.node_dir()), self.bundled)

    def test_without_bundle_helpers_do_not_use_local_node_for_sdk(self):
        self.poison()
        self.assertIsNone(nodebridge.node_dir())
        self.assertIsNone(nodebridge.include_dir())
        # npm keeps the existing fallbacks (build-time record / NODE_DIR / PATH)
        p = nodebridge.npm_path()
        self.assertIsNotNone(p)
        self.assertFalse(str(p).startswith(str(self.bundled)))

    # -- npm environment ---------------------------------------------------------
    def test_prepare_npm_env_forces_bundled_nodedir(self):
        make_sdk(self.bundled)
        self.poison()
        os.environ["npm_package_config_node_gyp_nodedir"] = str(self.local)
        nbmain.prepare_npm_env(["install", "some-native-addon"])
        vals = {k.lower(): v for k, v in os.environ.items() if "nodedir" in k.lower()}
        from nodebridge import sdk as nbsdk
        names = {*nbsdk.nodedir_env_names(), nbsdk.NODEDIR_ENV}   # Windows: also npm_config_nodedir
        self.assertEqual(vals, {n.lower(): str(self.bundled) for n in names})

    def test_prepare_npm_env_respects_cli_nodedir(self):
        make_sdk(self.bundled)
        self.poison()
        nbmain.prepare_npm_env(["install", "--nodedir", str(self.tmp / "x")])
        self.assertFalse([k for k in os.environ if "nodedir" in k.lower()])

    def test_prepare_npm_env_noop_without_sdk(self):
        self.poison()
        nbmain.prepare_npm_env(["install"])
        self.assertEqual(os.environ["npm_config_nodedir"], str(self.local))


    # -- custom Node.js tree (NODE_SOURCE_DIR) ------------------------------------
    def norm(self, p):
        return os.path.normcase(str(Path(p).resolve()))

    def nodedir_env(self):
        nbmain.prepare_npm_env(["install", "native-addon"])
        vals = {k.lower(): v for k, v in os.environ.items() if "nodedir" in k.lower()}
        return vals.get("npm_config_nodedir") or vals.get("npm_package_config_node_gyp_nodedir")

    @unittest.skipUnless(sys.platform == "win32", "Windows layout: node.exe tree -> SDK cache with Release\\node.lib copied from libnode.lib")
    def test_node_source_dir_tree_supplies_headers_and_nodedir(self):
        make_sdk(self.bundled)
        tree = make_tree(self.tmp / "node24")
        os.environ["NODE_SOURCE_DIR"] = str(tree)
        sdk = Path(nodebridge.node_dir())
        cache = Path(os.environ["NODEBRIDGE_SDK_CACHE"]).resolve()
        self.assertEqual(self.norm(sdk.parent), self.norm(cache))
        self.assertEqual((sdk / "include" / "node" / "node.h").read_text(), "// tree node.h\n")
        self.assertEqual(self.norm(nodebridge.include_dir()), self.norm(sdk / "include" / "node"))
        self.assertTrue((sdk / "include" / "node" / "v8.h").is_file())
        self.assertTrue((sdk / "include" / "node" / "uv.h").is_file())
        self.assertEqual((sdk / "Release" / "node.lib").read_bytes(), b"libnode import lib")
        self.assertEqual(self.norm(self.nodedir_env()), self.norm(sdk))
        self.assertEqual(self.norm(nodebridge.node_exe()), self.norm(tree / "out" / "Release" / "node.exe"))
        self.assertFalse((tree / "Release").exists(), "the source tree must not be modified")

    def test_node_dir_tree_supplies_headers(self):
        make_sdk(self.bundled)
        tree = make_tree(self.tmp / "nodeX")
        os.environ["NODE_DIR"] = str(tree)
        self.assertEqual((Path(nodebridge.include_dir()) / "node.h").read_text(), "// tree node.h\n")

    def test_without_node_source_dir_uses_wheel_sdk(self):
        make_sdk(self.bundled)
        self.assertEqual(self.norm(nodebridge.node_dir()), self.norm(self.bundled))
        self.assertEqual(self.norm(nodebridge.include_dir()), self.norm(self.bundled / "include" / "node"))
        self.assertEqual(self.norm(self.nodedir_env()), self.norm(self.bundled))

    def test_node_source_dir_without_node_exe_keeps_wheel_sdk(self):
        make_sdk(self.bundled)
        tree = make_tree(self.tmp / "noexe")
        (tree / "out" / "Release" / "node.exe").unlink()
        os.environ["NODE_SOURCE_DIR"] = str(tree)
        self.assertEqual(self.norm(nodebridge.node_dir()), self.norm(self.bundled))

    def test_explicit_nodebridge_node_dir_beats_node_source_dir(self):
        make_sdk(self.bundled)
        os.environ["NODE_SOURCE_DIR"] = str(make_tree(self.tmp / "node24"))
        other = make_sdk(self.tmp / "explicit_sdk")
        os.environ["NODEBRIDGE_NODE_DIR"] = str(other)
        self.assertEqual(self.norm(nodebridge.node_dir()), self.norm(other))

    def test_nodebridge_node_exe_pairs_with_its_tree(self):
        make_sdk(self.bundled)
        tree = make_tree(self.tmp / "exe_tree")
        os.environ["NODEBRIDGE_NODE_EXE"] = str(tree / "out" / "Release" / "node.exe")
        self.assertEqual((Path(nodebridge.include_dir()) / "node.h").read_text(), "// tree node.h\n")

    def test_build_time_custom_tree_supplies_headers(self):
        make_sdk(self.bundled)
        tree = make_tree(self.tmp / "built_against")
        self.rt.NODE_ENV = "custom"
        self.rt.NODE_EXE = str(tree / "out" / "Release" / "node.exe")
        self.assertEqual((Path(nodebridge.include_dir()) / "node.h").read_text(), "// tree node.h\n")

    def test_build_time_prebuilt_tree_uses_wheel_sdk(self):
        make_sdk(self.bundled)
        tree = make_tree(self.tmp / "build" / "libnode-prebuilt" / "v26-x64")
        self.rt.NODE_ENV = "prebuilt"
        self.rt.NODE_EXE = str(tree / "out" / "Release" / "node.exe")
        self.assertEqual(self.norm(nodebridge.node_dir()), self.norm(self.bundled))

    def test_unix_system_libnode_ignores_node_source_dir_for_headers(self):
        make_sdk(self.bundled)
        os.environ["NODE_SOURCE_DIR"] = str(make_tree(self.tmp / "node24", exe="node"))
        with mock.patch.object(nbmain, "_is_win", lambda: False):
            self.rt.NODE_ENV = "system"
            self.assertEqual(self.norm(nodebridge.node_dir()), self.norm(self.bundled))
            self.rt.NODE_ENV = "custom"
            self.assertEqual((Path(nodebridge.include_dir()) / "node.h").read_text(), "// tree node.h\n")

    @unittest.skipUnless(sys.platform == "win32", "Windows layout: node.exe tree -> SDK cache with Release\\node.lib copied from libnode.lib")
    def test_sdk_cache_refreshes_when_tree_changes(self):
        tree = make_tree(self.tmp / "node24")
        os.environ["NODE_SOURCE_DIR"] = str(tree)
        sdk1 = nodebridge.node_dir()
        (tree / "out" / "Release" / "libnode.lib").write_bytes(b"new libnode import lib")
        sdk2 = nodebridge.node_dir()
        self.assertEqual(sdk1, sdk2)
        self.assertEqual((Path(sdk2) / "Release" / "node.lib").read_bytes(), b"new libnode import lib")


if __name__ == "__main__":
    unittest.main()