"""tools/vcruntime_bundle.py: MSVC redist discovery and mangled VC runtime bundling (Windows)."""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import vcruntime_bundle as vcb  # noqa: E402

IS_WIN = sys.platform == "win32"


def _fake_redist(base: Path, version: str, arch: str, crt: str = "Microsoft.VC143.CRT") -> Path:
    d = base / version / arch / crt
    d.mkdir(parents=True, exist_ok=True)
    (d / "msvcp140.dll").write_bytes(b"x")
    return d


class RedistDiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_vcrt_"))
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for k in (vcb.OVERRIDE_ENV, "VCToolsRedistDir"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_override_crt_dir(self):
        crt = _fake_redist(self.tmp / "r", "14.44.35112", "x64")
        os.environ[vcb.OVERRIDE_ENV] = str(crt)
        self.assertEqual(vcb.find_redist_crt("x64")[0], crt)

    def test_override_parent_picks_newest_version(self):
        _fake_redist(self.tmp / "r", "14.40.33807", "x64")
        new = _fake_redist(self.tmp / "r", "14.44.35112", "x64")
        os.environ[vcb.OVERRIDE_ENV] = str(self.tmp / "r")
        self.assertEqual(vcb.find_redist_crt("x64")[0], new)

    def test_invalid_override_is_an_error(self):
        os.environ[vcb.OVERRIDE_ENV] = str(self.tmp / "nope")
        with self.assertRaises(vcb.VCRuntimeError):
            vcb.find_redist_crt("x64")

    def test_vctools_redist_dir(self):
        crt = _fake_redist(self.tmp / "r", "14.44.35112", "x64")
        os.environ["VCToolsRedistDir"] = str(self.tmp / "r" / "14.44.35112")
        with mock.patch.object(vcb, "_vswhere_installations", lambda: []):
            self.assertEqual(vcb.find_redist_crt("x64")[0], crt)

    def test_path_is_never_searched(self):
        on_path = self.tmp / "jdk8" / "bin"
        on_path.mkdir(parents=True)
        (on_path / "msvcp140.dll").write_bytes(b"old")
        os.environ["PATH"] = str(on_path) + os.pathsep + os.environ.get("PATH", "")
        with mock.patch.object(vcb, "_vswhere_installations", lambda: []):
            crt, searched = vcb.find_redist_crt("x64")
        self.assertIsNone(crt)
        self.assertFalse(any(str(on_path) in s for s in searched))

    def test_onecore_is_skipped(self):
        desktop = _fake_redist(self.tmp / "r", "14.44.35112", "x64")
        one = self.tmp / "r" / "14.44.35112" / "onecore" / "x64" / "Microsoft.VC143.CRT"
        one.mkdir(parents=True)
        (one / "msvcp140.dll").write_bytes(b"x")
        os.environ[vcb.OVERRIDE_ENV] = str(self.tmp / "r")
        self.assertEqual(vcb.find_redist_crt("x64")[0], desktop)

    def test_mangled_name_pattern(self):
        self.assertTrue(vcb.MANGLED_RE.match("msvcp140-" + "a" * 32 + ".dll"))
        self.assertTrue(vcb.MANGLED_RE.match("vcruntime140_1-" + "0" * 32 + ".dll"))
        self.assertFalse(vcb.MANGLED_RE.match("msvcp140.dll"))
        self.assertTrue(vcb.is_vc_runtime("MSVCP140_ATOMIC_WAIT.dll"))
        self.assertFalse(vcb.is_vc_runtime("libnode.dll"))


@unittest.skipUnless(IS_WIN, "PE binaries / MSVC redist are Windows-only")
class BundleTest(unittest.TestCase):
    def setUp(self):
        import importlib.util
        if importlib.util.find_spec("delvewheel") is None:
            self.skipTest("delvewheel not installed")
        self.crt, _ = vcb.find_redist_crt("x64")
        if self.crt is None or not (self.crt / "msvcp140.dll").is_file():
            self.skipTest("no x64 MSVC redistributable on this machine")
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_vcb_"))

    def tearDown(self):
        shutil.rmtree(getattr(self, "tmp", "/nonexistent"), ignore_errors=True)

    def _binaries(self):
        # use the redist msvcp140 itself (renamed libnode.dll) as a stand-in bundled binary:
        # it imports VCRUNTIME140 (+ _1 on x64)
        cands = [Path(p) for p in [os.environ.get("NODEBRIDGE_TEST_LIBNODE")] if p]
        cands += sorted((ROOT / "build" / "libnode-prebuilt").glob("**/out/Release/libnode.dll"))
        real = next((p for p in cands if p.is_file()), None)
        if real is None:
            self.skipTest("local libnode.dll not available")
        dst = self.tmp / "libnode.dll"
        shutil.copy2(real, dst)
        return [dst]

    def test_bundle_mangles_and_patches(self):
        bins = self._binaries()
        names = vcb.bundle_vcruntime(self.tmp, "x64", bins)
        self.assertTrue(any(n.lower().startswith("msvcp140-") for n in names), names)
        present = {p.name for p in self.tmp.glob("*.dll")}
        for n in names:
            self.assertIn(n, present)
            self.assertTrue(vcb.MANGLED_RE.match(n), n)
        for b in bins + [self.tmp / n for n in names]:
            imps = vcb.pe_imports(b)
            self.assertFalse([d for d in imps if vcb.is_vc_runtime(d)], (b.name, imps))
            for d in imps:
                if vcb.MANGLED_RE.match(d):
                    self.assertIn(d, names)
        ver = vcb.pe_file_version(self.tmp / next(n for n in names if n.lower().startswith("msvcp140-")))
        self.assertIsNotNone(ver)
        self.assertGreaterEqual(ver[:2], (14, 40))

    def test_idempotent_rerun(self):
        bins = self._binaries()
        names = vcb.bundle_vcruntime(self.tmp, "x64", bins)
        before = {p.name: p.read_bytes() for p in self.tmp.glob("*.dll")}
        self.assertEqual(vcb.bundle_vcruntime(self.tmp, "x64", bins), names)
        after = {p.name: p.read_bytes() for p in self.tmp.glob("*.dll")}
        self.assertEqual(before, after)

    def test_missing_redist_fails_clearly(self):
        bins = self._binaries()
        with mock.patch.dict(os.environ, {vcb.OVERRIDE_ENV: ""}), \
                mock.patch.object(vcb, "find_redist_crt", lambda arch: (None, ["VCToolsRedistDir"])):
            with self.assertRaises(vcb.VCRuntimeError) as cm:
                vcb.bundle_vcruntime(self.tmp, "x64", bins)
        self.assertIn(vcb.DISABLE_ENV, str(cm.exception))


if __name__ == "__main__":
    unittest.main()
