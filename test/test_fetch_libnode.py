"""Unit tests for tools/fetch_libnode.py (no GitHub download required)."""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import fetch_libnode as fl  # noqa: E402

ARM64_ZIP = Path("/tmp/libnode-inspect/libnode-win-arm64.zip")
ARM64_SHA = "0bdd3103ffe29e2ff89ee822d3ea45f0567f91e4077dad14a4d64c20c8b82418"


class EnvGuard:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.old = {}

    def __enter__(self):
        for k, v in self.kwargs.items():
            self.old[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return self

    def __exit__(self, *exc):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestNormalizeAndSha(unittest.TestCase):
    def test_normalize_tag(self):
        self.assertEqual(fl.normalize_tag("26.14.0"), "v26.14.0")
        self.assertEqual(fl.normalize_tag("v26.14.0"), "v26.14.0")
        self.assertEqual(fl.normalize_tag("latest"), "latest")
        self.assertEqual(fl.normalize_tag(" 26.14.0 "), "v26.14.0")

    def test_tag_major(self):
        self.assertEqual(fl.tag_major("v26.14.0"), 26)
        self.assertEqual(fl.tag_major("22.23.5"), 22)
        self.assertIsNone(fl.tag_major("latest"))

    def test_parse_sha256_sidecar(self):
        text = f"{ARM64_SHA}  libnode-win-arm64.zip\r\n"
        self.assertEqual(fl.parse_sha256_sidecar(text), ARM64_SHA)
        self.assertEqual(fl.parse_sha256_sidecar(ARM64_SHA + "\n"), ARM64_SHA)
        self.assertEqual(fl.parse_sha256_sidecar("  " + ARM64_SHA + " *foo\n"), ARM64_SHA)
        self.assertIsNone(fl.parse_sha256_sidecar("not-a-hash"))


class TestArch(unittest.TestCase):
    def test_explicit_arch(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_ARCH="ARM64", VSCMD_ARG_TGT_ARCH="x86",
                      _PYTHON_HOST_PLATFORM=None):
            self.assertEqual(fl.target_arch(), "arm64")

    def test_vscmd(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_ARCH=None, VSCMD_ARG_TGT_ARCH="amd64",
                      _PYTHON_HOST_PLATFORM=None):
            self.assertEqual(fl.target_arch(), "x64")

    def test_host_platform_win32(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_ARCH=None, VSCMD_ARG_TGT_ARCH=None,
                      _PYTHON_HOST_PLATFORM="win32"):
            self.assertEqual(fl.target_arch(), "x86")

    def test_host_platform_arm64(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_ARCH=None, VSCMD_ARG_TGT_ARCH=None,
                      _PYTHON_HOST_PLATFORM="win-arm64"):
            self.assertEqual(fl.target_arch(), "arm64")

    def test_aliases(self):
        self.assertEqual(fl._canonical_arch("x86_64"), "x64")
        self.assertEqual(fl._canonical_arch("ia32"), "x86")
        self.assertEqual(fl._canonical_arch("aarch64"), "arm64")
        with self.assertRaises(SystemExit):
            fl._canonical_arch("ppc64")


class TestResolveUrl(unittest.TestCase):
    def test_defaults(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_URL=None, NODEBRIDGE_LIBNODE_REPO=None,
                      NODEBRIDGE_LIBNODE_TAG=None, NODEBRIDGE_LIBNODE_ASSET=None,
                      NODEBRIDGE_LIBNODE_ARCH="x64", VSCMD_ARG_TGT_ARCH=None,
                      _PYTHON_HOST_PLATFORM=None):
            self.assertEqual(
                fl.resolve_url(),
                "https://github.com/Locked-chess-official/windows_node_build/"
                "releases/download/v26.14.0/libnode-win-x64.zip",
            )

    def test_tag_without_v(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_URL=None, NODEBRIDGE_LIBNODE_REPO=None,
                      NODEBRIDGE_LIBNODE_TAG="26.14.0", NODEBRIDGE_LIBNODE_ASSET=None,
                      NODEBRIDGE_LIBNODE_ARCH="arm64"):
            url = fl.resolve_url()
            self.assertTrue(url.endswith("/v26.14.0/libnode-win-arm64.zip"))

    def test_x86_rejected_on_v26(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_URL=None, NODEBRIDGE_LIBNODE_REPO=None,
                      NODEBRIDGE_LIBNODE_TAG="v26.14.0", NODEBRIDGE_LIBNODE_ASSET=None,
                      NODEBRIDGE_LIBNODE_ARCH="x86"):
            with self.assertRaises(SystemExit) as e:
                fl.resolve_url()
            self.assertIn("x86", str(e.exception))
            self.assertIn("22", str(e.exception))

    def test_x86_default_tag_is_v22(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_URL=None, NODEBRIDGE_LIBNODE_REPO=None,
                      NODEBRIDGE_LIBNODE_TAG=None, NODEBRIDGE_LIBNODE_ASSET=None,
                      NODEBRIDGE_LIBNODE_ARCH="x86"):
            self.assertEqual(
                fl.resolve_url(),
                "https://github.com/Locked-chess-official/windows_node_build/"
                "releases/download/v22.23.5/libnode-win-x86.zip",
            )

    def test_explicit_v22_tag_for_x86(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_URL=None, NODEBRIDGE_LIBNODE_REPO=None,
                      NODEBRIDGE_LIBNODE_TAG="v22.23.5", NODEBRIDGE_LIBNODE_ASSET=None,
                      NODEBRIDGE_LIBNODE_ARCH="x86"):
            self.assertTrue(fl.resolve_url().endswith("/v22.23.5/libnode-win-x86.zip"))
    def test_explicit_url_wins(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_URL="https://example.com/a.zip",
                      NODEBRIDGE_LIBNODE_TAG="v1.0.0"):
            self.assertEqual(fl.resolve_url(), "https://example.com/a.zip")

    def test_requested_flags(self):
        with EnvGuard(NODEBRIDGE_LIBNODE_URL=None, NODEBRIDGE_LIBNODE_REPO=None,
                      NODEBRIDGE_LIBNODE_TAG=None, NODEBRIDGE_LIBNODE_ASSET=None,
                      NODEBRIDGE_LIBNODE_SHA256=None, NODEBRIDGE_FETCH_LIBNODE=None):
            self.assertFalse(fl.explicitly_requested())
            self.assertFalse(fl.fetch_disabled())
        with EnvGuard(NODEBRIDGE_LIBNODE_TAG="v26.14.0", NODEBRIDGE_FETCH_LIBNODE=None):
            self.assertTrue(fl.explicitly_requested())
        with EnvGuard(NODEBRIDGE_FETCH_LIBNODE="0", NODEBRIDGE_LIBNODE_TAG="v26.14.0"):
            self.assertTrue(fl.fetch_disabled())
            self.assertFalse(fl.explicitly_requested())
        with EnvGuard(NODEBRIDGE_FETCH_LIBNODE="1", NODEBRIDGE_LIBNODE_TAG=None,
                      NODEBRIDGE_LIBNODE_URL=None, NODEBRIDGE_LIBNODE_REPO=None,
                      NODEBRIDGE_LIBNODE_ASSET=None, NODEBRIDGE_LIBNODE_SHA256=None):
            self.assertTrue(fl.explicitly_requested())


class TestCacheAndExtract(unittest.TestCase):
    def test_cache_slot(self):
        dest = Path("/tmp/dest")
        url = ("https://github.com/Locked-chess-official/windows_node_build/"
               "releases/download/v26.14.0/libnode-win-x64.zip")
        self.assertEqual(fl._cache_slot(dest, url), dest / "v26.14.0-x64")

    def test_extract_real_arm64_zip(self):
        if not ARM64_ZIP.exists():
            self.skipTest("arm64 zip not present on this machine")
        got = hashlib.sha256(ARM64_ZIP.read_bytes()).hexdigest()
        self.assertEqual(got, ARM64_SHA)
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "root"
            fl._extract(ARM64_ZIP, out)
            self.assertTrue(fl._valid(out))
            self.assertTrue((out / "BUILD-INFO.json").exists())
            self.assertTrue((out / "deps" / "npm" / "LICENSE").exists())
            self.assertTrue((out / "config.gypi").exists())

    def test_fetch_from_local_path_and_cache(self):
        if not ARM64_ZIP.exists():
            self.skipTest("arm64 zip not present on this machine")
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            with EnvGuard(NODEBRIDGE_LIBNODE_SHA256=ARM64_SHA, NODEBRIDGE_LIBNODE_PDB=None,
                          NODEBRIDGE_LIBNODE_ARCH="arm64"):
                root = fl.fetch(dest, url=str(ARM64_ZIP), sha256=ARM64_SHA)
                self.assertTrue(fl._valid(root))
                # second call hits the cache (no re-extract needed; marker present)
                marker = root.parent / fl.MARKER
                self.assertTrue(marker.exists())
                again = fl.fetch(dest, url=str(ARM64_ZIP), sha256=ARM64_SHA)
                self.assertEqual(again, root)

    def test_sha_mismatch(self):
        if not ARM64_ZIP.exists():
            self.skipTest("arm64 zip not present on this machine")
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            with self.assertRaises(SystemExit) as e:
                fl.fetch(dest, url=str(ARM64_ZIP), sha256="0" * 64)
            self.assertIn("sha256 mismatch", str(e.exception))


if __name__ == "__main__":
    unittest.main()
