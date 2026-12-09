"""node.dll forwarder (tools/node_dll.py, setup.py::_ship_node_dll, nodebridge._preload_node_dll).

    python test/test_node_dll.py -v

Toolchain tests run the real MSVC tools (Windows with the build tools only; skipped otherwise). They
use a tiny synthetic libnode.dll, so no Node.js build is needed; a real libnode.dll is additionally
checked when NODE_SOURCE_DIR / NODE_DIR / NODEBRIDGE_TEST_LIBNODE points at one.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(HERE))

import node_dll as nd  # noqa: E402

IS_WIN = sys.platform == "win32"


def _toolchain_ok(arch):
    if not IS_WIN:
        return False
    try:
        nd.resolve_toolchain(arch)
        return True
    except nd.NodeDllError:
        return False


def _tools_prefix(tc):
    if tc["kind"] == "vcvarsall":
        return [f'call "{tc["vcvarsall"]}" {tc["arg"]} >nul', "if errorlevel 1 exit /b 101"], "cl", "link"
    return [], f'"{tc["cl"]}"', f'"{tc["link"]}"'


def make_fake_libnode(dest: Path, arch: str, names=("napi_a", "uv_b"), data=("node_vt",)) -> Path:
    """A real PE named libnode.dll exporting `names` (code) and `data` (variables), no CRT."""
    work = dest.parent / ("fake_" + dest.stem + str(abs(hash(tuple(names) + tuple(data)))))
    work.mkdir(parents=True, exist_ok=True)
    (work / "fake.c").write_text("".join(f"int {n}(void){{return 1;}}\n" for n in names) +
                                 "".join(f"int {d} = 7;\n" for d in data), encoding="ascii")
    (work / "fake.def").write_text("EXPORTS\n" + "".join(f"    {n}\n" for n in names) +
                                   "".join(f"    {d} DATA\n" for d in data), encoding="ascii")
    tc = nd.resolve_toolchain(arch)
    pre, cl, link = _tools_prefix(tc)
    lines = ["@echo off", *pre, f"{cl} /nologo /c /Zl /GS- fake.c", "if errorlevel 1 exit /b 102",
             f"{link} /nologo /DLL /NOENTRY /NODEFAULTLIB /MACHINE:{nd.LINK_MACHINE[arch]} /DEF:fake.def "
             f"/OUT:libnode.dll fake.obj", "if errorlevel 1 exit /b 103"]
    (work / "b.cmd").write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
    env = nd.clean_vc_env() if tc["kind"] == "vcvarsall" else None
    r = subprocess.run(["cmd", "/d", "/c", "b.cmd"], cwd=work, env=env, capture_output=True, text=True,
                       errors="replace")
    if r.returncode:
        raise RuntimeError(r.stdout + r.stderr)
    shutil.copy2(work / "libnode.dll", dest)
    return dest


def build_consumer(dest: Path, arch: str, implib: Path) -> Path:
    """consumer.dll standing in for nodebridge.pyd: calls two functions and reads one variable of
    libnode through node_fwd.lib (the import library of node.dll)."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "consumer.c").write_text(
        "__declspec(dllimport) int napi_a(void);\n__declspec(dllimport) int uv_b(void);\n"
        "__declspec(dllimport) extern int node_vt;\n"
        "__declspec(dllexport) int consume(void){ return napi_a() + uv_b() + node_vt; }\n", encoding="ascii")
    tc = nd.resolve_toolchain(arch)
    pre, cl, link = _tools_prefix(tc)
    shutil.copy2(implib, dest / "node_fwd.lib")
    lines = ["@echo off", *pre, f"{cl} /nologo /c /Zl /GS- consumer.c", "if errorlevel 1 exit /b 102",
             f"{link} /nologo /DLL /NOENTRY /NODEFAULTLIB /MACHINE:{nd.LINK_MACHINE[arch]} /OUT:consumer.dll "
             "consumer.obj node_fwd.lib", "if errorlevel 1 exit /b 103"]
    (dest / "b.cmd").write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
    env = nd.clean_vc_env() if tc["kind"] == "vcvarsall" else None
    r = subprocess.run(["cmd", "/d", "/c", "b.cmd"], cwd=dest, env=env, capture_output=True, text=True,
                       errors="replace")
    if r.returncode:
        raise RuntimeError(r.stdout + r.stderr)
    return dest / "consumer.dll"


class DefGenerationTest(unittest.TestCase):
    def test_def_text_matches_node_def_layout(self):
        text, skipped = nd.generate_node_def(["uv_run", "napi_a", "??_7X@v8@@6B@"], ["??_7X@v8@@6B@"])
        self.assertEqual(skipped, [])
        self.assertEqual(text.splitlines(), [
            "LIBRARY node", "EXPORTS",
            "    ??_7X@v8@@6B@ = libnode.??_7X@v8@@6B@ DATA",
            "    napi_a = libnode.napi_a",
            "    uv_run = libnode.uv_run"])

    def test_unsafe_names_are_reported_not_written(self):
        text, skipped = nd.generate_node_def(["ok", "bad name", "x=y", ""])
        self.assertEqual(sorted(skipped), sorted(["bad name", "x=y", ""]))
        self.assertIn("ok = libnode.ok", text)
        self.assertNotIn("bad name", text)

    def test_import_def(self):
        text = nd.generate_import_def(["b", "a"], ["b"])
        self.assertEqual(text.splitlines(), ["LIBRARY libnode.dll", "EXPORTS", "    a", "    b DATA"])


AUTO_EXPORTS = [
    "??__M?$TimeBase@VThreadTicks@base@v8@@@time_internal@base@v8@@QEBA?A?<auto>@@AEBV0123@@Z",
    "??__M?$TimeBase@VTime@base@v8@@@time_internal@base@v8@@QEBA?A?<auto>@@AEBV0123@@Z",
    "??__M?$TimeBase@VTimeTicks@base@v8@@@time_internal@base@v8@@QEBA?A?<auto>@@AEBV0123@@Z",
    "??__MTimeDelta@base@v8@@QEBA?A?<auto>@@AEBV012@@Z",
]


def _upstream_def(names, data=()) -> str:
    """node.def as Node's tools/gen_node_def.cc writes it (no LIBRARY line)."""
    return "EXPORTS\n" + "".join(f"    {n} = libnode.{n}" + (" DATA" if n in data else "") + "\n"
                                 for n in sorted(names))


class AutoExportFilterTest(unittest.TestCase):
    """v26 libnode exports C++20 operator<=> with deduced return type (`?<auto>`)."""

    def test_auto_names_are_written_unquoted_like_gen_node_def(self):
        text, skipped = nd.generate_node_def(["uv_run", *AUTO_EXPORTS])
        self.assertEqual(skipped, [])
        for n in AUTO_EXPORTS:
            self.assertIn(f"    {n} = libnode.{n}\n", text)
        self.assertNotIn('"', text)

    def test_unrepresentable_names_are_skipped_not_fatal(self):
        self.assertEqual(nd.skipped_exports(["ok", "a b", "a;b", "a=b", 'a"b', ""]),
                         sorted(["a b", "a;b", "a=b", 'a"b', ""]))
        self.assertEqual(nd.skipped_exports(AUTO_EXPORTS), [])

    def test_parse_upstream_node_def(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td, "node.def")
            p.write_text(_upstream_def(["uv_run", "vt", *AUTO_EXPORTS], data={"vt"}), encoding="ascii")
            entries, problems = nd.parse_node_def(p)
            self.assertEqual(problems, [])
            self.assertEqual(set(entries), {"uv_run", "vt", *AUTO_EXPORTS})
            self.assertTrue(entries["vt"])
            self.assertFalse(entries["uv_run"])
            p.write_text("EXPORTS\n    a = other.a\n    garbage line here\n", encoding="ascii")
            _entries, problems = nd.parse_node_def(p)
            self.assertEqual(len(problems), 2)


@unittest.skipUnless(IS_WIN, "Windows only")
class SourcePreferenceTest(unittest.TestCase):
    """shipped node.dll > tree node.def > self-generated."""

    @classmethod
    def setUpClass(cls):
        if not _toolchain_ok("x64"):
            raise unittest.SkipTest("no MSVC toolset for x64")
        cls.tmp = Path(tempfile.mkdtemp(prefix="nb_ndll_src_"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _tree(self, name, with_def=False, with_dll=False):
        d = self.tmp / name / "out" / "Release"
        d.mkdir(parents=True)
        lib = make_fake_libnode(d / "libnode.dll", "x64")
        pe = nd.PEInfo(lib)
        if with_def:
            (d / "node.def").write_text(_upstream_def(pe.exports, pe.data_exports), encoding="ascii")
        if with_dll:
            nd.build_node_dll(lib, d / "node.dll")
        return d, lib

    def test_generated_when_nothing_is_shipped(self):
        d, lib = self._tree("gen")
        state, info = nd.ensure_node_dll(lib, self.tmp / "gen" / "o" / "node.dll",
                                         self.tmp / "gen" / "o" / "node_fwd.lib")
        self.assertEqual((state, info["source"]), ("built", "generated"))

    def test_tree_node_def_is_used(self):
        d, lib = self._tree("def", with_def=True)
        state, info = nd.ensure_node_dll(lib, self.tmp / "def" / "o" / "node.dll",
                                         self.tmp / "def" / "o" / "node_fwd.lib")
        self.assertEqual((state, info["source"]), ("built", "node.def"))
        self.assertEqual(nd.node_dll_problems(self.tmp / "def" / "o" / "node.dll", lib), [])

    def test_stale_tree_node_def_is_ignored(self):
        d, lib = self._tree("stale", with_def=True)
        (d / "node.def").write_text(_upstream_def(["napi_a"]), encoding="ascii")
        _state, info = nd.ensure_node_dll(lib, self.tmp / "stale" / "o" / "node.dll")
        self.assertEqual(info["source"], "generated")

    def test_shipped_node_dll_plus_shipped_node_fwd_lib(self):
        d, lib = self._tree("ship2", with_def=True, with_dll=True)
        nd.make_forwarder_import_lib(nd.PEInfo(lib).exports, nd.PEInfo(lib).data_exports, "x64",
                                     self.tmp / "ship2" / "w", d / "node_fwd.lib")
        self.assertEqual(nd.import_lib_dll_names(d / "node_fwd.lib"), {"node.dll"})
        out, imp = self.tmp / "ship2" / "o" / "node.dll", self.tmp / "ship2" / "o" / "node_fwd.lib"
        _state, info = nd.ensure_node_dll(lib, out, imp)
        self.assertEqual(info["source"], "shipped-node.dll+node_fwd.lib")
        self.assertEqual(imp.read_bytes(), (d / "node_fwd.lib").read_bytes())

    def test_exe_targeted_node_lib_is_never_used(self):
        d, lib = self._tree("exe", with_dll=True)
        # pretend: an import library whose member names node.exe
        (d / "node_fwd.lib").write_bytes(b"!<arch>\n" + b"\x00node.exe\x00")
        self.assertIsNone(nd.shipped_node_fwd_lib(lib))
        _state, info = nd.ensure_node_dll(lib, self.tmp / "exe" / "o" / "node.dll",
                                          self.tmp / "exe" / "o" / "node_fwd.lib")
        self.assertEqual(info["source"], "shipped-node.dll")
        self.assertEqual(nd.import_lib_dll_names(self.tmp / "exe" / "o" / "node_fwd.lib"), {"node.dll"})


    def test_shipped_node_dll_wins_and_import_lib_targets_node_dll(self):
        d, lib = self._tree("ship", with_def=True, with_dll=True)
        out = self.tmp / "ship" / "o" / "node.dll"
        imp = self.tmp / "ship" / "o" / "node_fwd.lib"
        state, info = nd.ensure_node_dll(lib, out, imp)
        self.assertEqual((state, info["source"]), ("built", "shipped-node.dll"))
        self.assertEqual(out.read_bytes(), (d / "node.dll").read_bytes())
        self.assertTrue(imp.is_file())
        self.assertEqual(nd.ensure_node_dll(lib, out, imp)[0], "current")
        # link mode: the tree's own node.dll is the output
        state, info = nd.ensure_node_dll(lib, d / "node.dll", imp)
        self.assertEqual((state, info["source"]), ("current", "shipped-node.dll"))


class ToolchainResolutionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_ndll_"))
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        for k in list(os.environ):
            if k.upper().startswith(("NODEBRIDGE_NODE_DLL", "NODEBRIDGE_VCVARS")) or \
                    k.upper().startswith(nd._VC_ENV_PREFIXES) or k.upper() in nd._VC_ENV_EXACT:
                os.environ.pop(k)

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_vs(self, host, target, ver="14.44.1"):
        inst = self.tmp / "VS"
        d = inst / "VC" / "Tools" / "MSVC" / ver / "bin" / nd.HOST_DIR[host] / target
        d.mkdir(parents=True, exist_ok=True)
        for t in ("cl.exe", "link.exe", "lib.exe"):
            (d / t).write_bytes(b"")
        bat = inst / "VC" / "Auxiliary" / "Build" / "vcvarsall.bat"
        bat.parent.mkdir(parents=True, exist_ok=True)
        bat.write_text("@echo off\n")
        return inst, d

    def test_vcvars_argument_per_host_and_target(self):
        want = {("x64", "x64"): "x64", ("x64", "x86"): "x64_x86", ("x64", "arm64"): "x64_arm64",
                ("arm64", "arm64"): "arm64"}
        for (host, target), arg in want.items():
            inst, _ = self._fake_vs(host, target)
            with mock.patch.object(nd, "host_arch", return_value=host), \
                    mock.patch.object(nd, "vs_installations", return_value=[inst]):
                tc = nd.resolve_toolchain(target)
            self.assertEqual((tc["kind"], tc["arg"]), ("vcvarsall", arg), (host, target))

    def test_missing_target_toolset_is_a_clear_error(self):
        inst, _ = self._fake_vs("x64", "x64")           # no arm64 tools
        with mock.patch.object(nd, "host_arch", return_value="x64"), \
                mock.patch.object(nd, "vs_installations", return_value=[inst]):
            with self.assertRaises(nd.NodeDllError) as cm:
                nd.resolve_toolchain("arm64")
        msg = str(cm.exception)
        self.assertIn("arm64", msg)
        self.assertIn("NODEBRIDGE_BUNDLE_NODE_DLL=0", msg)

    def test_arm64_host_falls_back_to_x64_hosted_cross_tools(self):
        inst, _ = self._fake_vs("x64", "arm64")
        with mock.patch.object(nd, "host_arch", return_value="arm64"), \
                mock.patch.object(nd, "vs_installations", return_value=[inst]):
            tc = nd.resolve_toolchain("arm64")
        self.assertEqual((tc["kind"], tc["arg"]), ("vcvarsall", "x64_arm64"))

    def test_loaded_vcvars_for_the_same_target_is_used_by_full_path(self):
        inst, d = self._fake_vs("x64", "x86")
        os.environ.update(VCToolsInstallDir=str(inst / "VC" / "Tools" / "MSVC" / "14.44.1") + os.sep,
                          VSCMD_ARG_TGT_ARCH="x86", VSCMD_ARG_HOST_ARCH="x64", VCINSTALLDIR=str(inst / "VC"))
        with mock.patch.object(nd, "vs_installations", side_effect=AssertionError("vswhere not needed")):
            tc = nd.resolve_toolchain("x86")
        self.assertEqual(tc["kind"], "loaded")
        self.assertEqual(Path(tc["link"]), d / "link.exe")

    def test_loaded_vcvars_for_another_target_is_ignored(self):
        inst, _ = self._fake_vs("x64", "x64")
        os.environ.update(VCToolsInstallDir=str(inst / "VC" / "Tools" / "MSVC" / "14.44.1") + os.sep,
                          VSCMD_ARG_TGT_ARCH="x64", VSCMD_ARG_HOST_ARCH="x64")
        inst86, _ = self._fake_vs("x64", "x86", ver="14.43.0")
        with mock.patch.object(nd, "host_arch", return_value="x64"), \
                mock.patch.object(nd, "vs_installations", return_value=[inst86]):
            tc = nd.resolve_toolchain("x86")
        self.assertEqual((tc["kind"], tc["arg"]), ("vcvarsall", "x64_x86"))

    def test_path_link_exe_is_never_used(self):
        # a link.exe on PATH (Git's coreutils one) must not be picked up
        (self.tmp / "bin").mkdir()
        (self.tmp / "bin" / "link.exe").write_bytes(b"")
        (self.tmp / "bin" / "cl.exe").write_bytes(b"")
        os.environ["PATH"] = str(self.tmp / "bin") + os.pathsep + os.environ.get("PATH", "")
        with mock.patch.object(nd, "host_arch", return_value="x64"), \
                mock.patch.object(nd, "vs_installations", return_value=[]):
            with self.assertRaises(nd.NodeDllError):
                nd.resolve_toolchain("x64")

    def test_overrides(self):
        inst, d = self._fake_vs("x64", "x64")
        os.environ["NODEBRIDGE_NODE_DLL_LINK"] = str(d / "link.exe")
        tc = nd.resolve_toolchain("x64")
        self.assertEqual((tc["kind"], Path(tc["cl"]), Path(tc["lib"])), ("override", d / "cl.exe", d / "lib.exe"))
        del os.environ["NODEBRIDGE_NODE_DLL_LINK"]
        os.environ["NODEBRIDGE_VCVARSALL"] = str(inst / "VC" / "Auxiliary" / "Build" / "vcvarsall.bat")
        os.environ["NODEBRIDGE_VCVARS_ARCH"] = "x64_arm64"
        tc = nd.resolve_toolchain("arm64")
        self.assertEqual((tc["kind"], tc["arg"]), ("vcvarsall", "x64_arm64"))
        os.environ["NODEBRIDGE_VCVARSALL"] = str(self.tmp / "nope.bat")
        with self.assertRaises(nd.NodeDllError):
            nd.resolve_toolchain("arm64")

    def test_host_arch_sees_through_32_bit_python(self):
        with mock.patch.dict(os.environ, {"PROCESSOR_ARCHITECTURE": "x86", "PROCESSOR_ARCHITEW6432": "AMD64"}):
            self.assertEqual(nd.host_arch(), "x64")
        with mock.patch.dict(os.environ, {"PROCESSOR_ARCHITECTURE": "ARM64"}):
            os.environ.pop("PROCESSOR_ARCHITEW6432", None)
            self.assertEqual(nd.host_arch(), "arm64")


class EnsureLogicTest(unittest.TestCase):
    def test_current_is_kept_and_stale_is_rebuilt(self):
        with tempfile.TemporaryDirectory() as td:
            lib, dll = Path(td, "libnode.dll"), Path(td, "node.dll")
            lib.write_bytes(b"x")
            with mock.patch.object(nd, "PEInfo", return_value=types.SimpleNamespace(exports={"a": None})), \
                    mock.patch.object(nd, "build_node_dll", return_value={"exports": 1}) as build:
                with mock.patch.object(nd, "node_dll_problems", return_value=[]):
                    self.assertEqual(nd.ensure_node_dll(lib, dll)[0], "built")      # missing
                dll.write_bytes(b"y")
                with mock.patch.object(nd, "node_dll_problems", return_value=[]):
                    self.assertEqual(nd.ensure_node_dll(lib, dll)[0], "current")
                    self.assertEqual(build.call_count, 1)
                with mock.patch.object(nd, "node_dll_problems", return_value=["export names differ"]):
                    self.assertEqual(nd.ensure_node_dll(lib, dll)[0], "built")      # stale
                    self.assertEqual(build.call_count, 2)
                with mock.patch.object(nd, "node_dll_problems", side_effect=ValueError("corrupt")):
                    self.assertFalse(nd.node_dll_is_current(dll, lib))              # unreadable -> rebuild

    def test_disabled_by_env(self):
        for v in ("0", "false", "no", "off"):
            with mock.patch.dict(os.environ, {nd.DISABLE_ENV: v}):
                self.assertFalse(nd.enabled())
        with mock.patch.dict(os.environ, {nd.DISABLE_ENV: "1"}):
            self.assertTrue(nd.enabled())


@unittest.skipUnless(IS_WIN, "Windows only")
class RealToolchainTest(unittest.TestCase):
    """Link real forwarder DLLs with the MSVC tools of each available target architecture."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="nb_ndll_real_"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _run_arch(self, arch):
        if not _toolchain_ok(arch):
            self.skipTest(f"no MSVC toolset for {arch} on this machine")
        d = self.tmp / arch
        d.mkdir(exist_ok=True)
        lib = make_fake_libnode(d / "libnode.dll", arch)
        info = nd.build_node_dll(lib, d / "node.dll")
        self.assertEqual(info["exports"], 3)
        self.assertEqual(info["data_exports"], 1)
        pe = nd.PEInfo(d / "node.dll")
        self.assertEqual(pe.arch, arch)
        self.assertFalse(pe.has_imports)
        self.assertEqual(pe.entry_rva, 0)
        self.assertEqual(pe.exports, {"napi_a": "libnode.napi_a", "uv_b": "libnode.uv_b",
                                      "node_vt": "libnode.node_vt"})
        self.assertEqual(nd.node_dll_problems(d / "node.dll", lib), [])
        return d, lib

    def test_x64(self):
        self._run_arch("x64")

    def test_x86(self):
        self._run_arch("x86")

    def test_arm64(self):
        self._run_arch("arm64")

    def test_validation_detects_wrong_dlls(self):
        d, lib = self._run_arch("x64")
        other = make_fake_libnode(d / "libnode2.dll", "x64", names=("napi_a", "uv_b", "extra"))
        self.assertTrue(nd.node_dll_problems(d / "node.dll", other))              # stale export set
        self.assertTrue(nd.node_dll_problems(lib, lib))                           # not forwarders
        if _toolchain_ok("x86"):
            x86 = make_fake_libnode(d / "libnode_x86.dll", "x86")
            self.assertTrue(any("machine" in p for p in nd.node_dll_problems(d / "node.dll", x86)))

    def test_regenerated_when_libnode_changes(self):
        d, lib = self._run_arch("x64")
        self.assertEqual(nd.ensure_node_dll(lib, d / "node.dll")[0], "current")
        newer = make_fake_libnode(d / "libnode_new.dll", "x64", names=("napi_a", "uv_b", "napi_new"))
        state, info = nd.ensure_node_dll(newer, d / "node.dll")
        self.assertEqual((state, info["exports"]), ("built", 4))
        self.assertEqual(nd.ensure_node_dll(newer, d / "node.dll")[0], "current")

    @unittest.skipUnless(nd.host_arch() == "x64" and sys.maxsize > 2**32, "needs an x64 process")
    def test_forwarders_resolve_to_the_loaded_libnode(self):
        d, lib = self._run_arch("x64")
        run = self.tmp / "run"
        run.mkdir(exist_ok=True)
        shutil.copy2(lib, run / "libnode.dll")
        shutil.copy2(d / "node.dll", run / "node.dll")
        code = (
            "import ctypes, sys\n"
            "from ctypes import wintypes\n"
            "k = ctypes.WinDLL('kernel32')\n"
            "k.LoadLibraryExW.restype = ctypes.c_void_p; k.LoadLibraryExW.argtypes=[wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD]\n"
            "k.GetProcAddress.restype = ctypes.c_void_p; k.GetProcAddress.argtypes=[ctypes.c_void_p, ctypes.c_char_p]\n"
            "ln = k.LoadLibraryExW(sys.argv[1], None, 8)\n"
            "nd = k.LoadLibraryExW(sys.argv[2], None, 8)\n"
            "assert ln and nd\n"
            "for n in (b'napi_a', b'uv_b', b'node_vt'):\n"
            "    a, b = k.GetProcAddress(ln, n), k.GetProcAddress(nd, n)\n"
            "    assert a and a == b, (n, a, b)\n"
            "print('ok')\n")
        r = subprocess.run([sys.executable, "-c", code, str(run / "libnode.dll"), str(run / "node.dll")],
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "ok"), r.stderr)

    def _implib_arch(self, arch):
        if not _toolchain_ok(arch):
            self.skipTest(f"no MSVC toolset for {arch} on this machine")
        d = self.tmp / ("imp_" + arch)
        d.mkdir(exist_ok=True)
        lib = make_fake_libnode(d / "libnode.dll", arch)
        state, info = nd.ensure_node_dll(lib, d / "node.dll", d / "node_fwd.lib")
        self.assertIn(state, ("built", "current"))
        self.assertTrue((d / "node_fwd.lib").is_file())
        self.assertEqual(nd.ensure_node_dll(lib, d / "node.dll", d / "node_fwd2.lib")[0], "current")
        return d, lib

    def test_import_library_resolves_functions_and_data_x86_and_x64(self):
        # the consumer links against node_fwd.lib: C symbol decoration (x86 `_name`) and DATA imports work
        import vcruntime_bundle as vcb
        for arch in ("x64", "x86"):
            if not _toolchain_ok(arch):
                continue
            d, lib = self._implib_arch(arch)
            consumer = build_consumer(d / "c", arch, d / "node_fwd.lib")
            imps = {x.lower() for x in vcb.pe_imports(consumer)}
            self.assertEqual(imps, {"node.dll"}, (arch, imps))

    @unittest.skipUnless(nd.host_arch() == "x64" and sys.maxsize > 2**32, "needs an x64 process")
    def test_loader_resolves_libnode_through_the_forwarders_with_default_search(self):
        d, lib = self._implib_arch("x64")
        consumer = build_consumer(d / "c", "x64", d / "node_fwd.lib")
        run = self.tmp / "loadrun"
        run.mkdir(exist_ok=True)
        for f in (consumer, d / "node.dll", lib):
            shutil.copy2(f, run / f.name)
        elsewhere = self.tmp / "elsewhere"                 # unrelated cwd
        elsewhere.mkdir(exist_ok=True)
        code = ("import ctypes, os, sys\n"
                "dll = ctypes.WinDLL(sys.argv[1])\n"
                "print(dll.consume())\n")
        env = {"SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"), "PATH": ""}
        r = subprocess.run([sys.executable, "-I", "-c", code, str(run / "consumer.dll")], cwd=elsewhere,
                           env=env, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "9"), r.stderr)       # 1 + 1 + 7
        # node.dll + libnode.dll in another directory, registered like nodebridge does for link mode
        far = self.tmp / "far"
        far.mkdir(exist_ok=True)
        shutil.copy2(d / "node.dll", far / "node.dll")
        shutil.copy2(lib, far / "libnode.dll")
        only = self.tmp / "only_consumer"
        only.mkdir(exist_ok=True)
        shutil.copy2(consumer, only / "consumer.dll")
        code2 = ("import ctypes, os, sys\n"
                 "try:\n"
                 "    ctypes.WinDLL(sys.argv[1]); print('unexpectedly loaded')\n"
                 "except OSError: print('not found')\n"
                 "os.add_dll_directory(sys.argv[2])\n"
                 "print(ctypes.WinDLL(sys.argv[1]).consume())\n")
        r = subprocess.run([sys.executable, "-I", "-c", code2, str(only / "consumer.dll"), str(far)],
                           cwd=elsewhere, env=env, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.split()), (0, ["not", "found", "9"]), r.stderr)

    def test_real_libnode_if_available(self):
        cands = [os.environ.get("NODEBRIDGE_TEST_LIBNODE")]
        for var in ("NODE_SOURCE_DIR", "NODE_DIR"):
            if os.environ.get(var):
                cands.append(str(Path(os.environ[var]) / "out" / "Release" / "libnode.dll"))
        lib = next((Path(c) for c in cands if c and Path(c).is_file()), None)
        if lib is None:
            self.skipTest("no real libnode.dll (NODEBRIDGE_TEST_LIBNODE / NODE_SOURCE_DIR)")
        arch = nd.PEInfo(lib).arch
        if not _toolchain_ok(arch):
            self.skipTest(f"no toolset for {arch}")
        out = self.tmp / "real" / "node.dll"
        info = nd.build_node_dll(lib, out)
        self.assertGreater(info["exports"], 5000)
        self.assertEqual(nd.node_dll_problems(out, lib), [])


def _load_setup():
    """setup.py with setuptools.setup() stubbed out (it is a script)."""
    import setuptools
    spec = importlib.util.spec_from_file_location("nb_setup_under_test", ROOT / "setup.py")
    mod = importlib.util.module_from_spec(spec)
    cwd = os.getcwd()
    os.chdir(ROOT)
    try:
        with mock.patch.object(setuptools, "setup"):
            spec.loader.exec_module(mod)
    finally:
        os.chdir(cwd)
    return mod


@unittest.skipUnless(IS_WIN, "Windows only: _prepare_node_dll / _ship_node_dll are Windows paths")
class SetupNodeDllTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.setup = _load_setup()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_ship_"))
        self.dest, self.tree = self.tmp / "pkg", self.tmp / "tree" / "out" / "Release"
        self.dest.mkdir()
        self.tree.mkdir(parents=True)
        (self.dest / "libnode.dll").write_bytes(b"x")
        (self.tree / "libnode.dll").write_bytes(b"x")
        self.build = self.setup.NodeBuildExt.__new__(self.setup.NodeBuildExt)
        self.node = types.SimpleNamespace(kind="shared", library=str(self.tree / "libnode.lib"),
                                          runtime_files=[str(self.tree / "libnode.dll")])
        p = mock.patch.dict(os.environ, {}, clear=False)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop(nd.DISABLE_ENV, None)
        p2 = mock.patch.object(self.setup, "NODE_DLL_BUILD", self.tmp / "build" / "node-dll")
        p2.start()
        self.addCleanup(p2.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _prepare(self, bundled, **kw):
        with mock.patch.object(self.setup, "bundle_runtime", return_value=bundled), \
                mock.patch.object(self.setup.node_dll, "ensure_node_dll", **kw) as m:
            res = self.build._prepare_node_dll(self.node)
        return res, m

    def _ok(self, lib, dll, implib):
        Path(dll).parent.mkdir(parents=True, exist_ok=True)
        Path(dll).write_bytes(b"nd")
        return "built", {"exports": 7, "size": 2}

    # ---- _prepare_node_dll: before the extension links -------------------------------------
    def test_bundled_prepares_in_the_build_dir_and_links_against_the_import_library(self):
        res, m = self._prepare(True, side_effect=self._ok)
        implib = self.setup.NODE_DLL_BUILD / "node_fwd.lib"
        self.assertEqual(res, str(implib))
        self.assertEqual(m.call_args[0], (self.tree / "libnode.dll", self.setup.NODE_DLL_BUILD / "node.dll", implib))
        self.assertFalse((self.tree / "node.dll").exists())

    def test_link_mode_generates_beside_the_trees_libnode(self):
        res, m = self._prepare(False, side_effect=self._ok)
        self.assertEqual(m.call_args[0][1], self.tree / "node.dll")
        self.assertEqual(res, str(self.setup.NODE_DLL_BUILD / "node_fwd.lib"))
        self.assertEqual(self.build._node_dll_file, self.tree / "node.dll")

    def test_bundled_failure_is_fatal(self):
        with self.assertRaises(SystemExit) as cm:
            self._prepare(True, side_effect=nd.NodeDllError("no MSVC for arm64"))
        self.assertIn("no MSVC for arm64", str(cm.exception))
        self.assertIn("NODEBRIDGE_BUNDLE_NODE_DLL=0", str(cm.exception))

    def test_opt_out_falls_back_to_libnode_lib(self):
        os.environ[nd.DISABLE_ENV] = "0"
        for bundled in (True, False):
            res, m = self._prepare(bundled, side_effect=self._ok)
            self.assertIsNone(res)
            m.assert_not_called()
            self.assertIsNone(self.build._node_dll_file)

    def test_link_mode_without_linker_or_write_access_falls_back_with_a_warning(self):
        for exc in (nd.NodeDllError("no toolset"), PermissionError("ro")):
            res, _ = self._prepare(False, side_effect=exc)
            self.assertIsNone(res)
            self.assertIsNone(self.build._node_dll_file)

    def test_link_mode_without_linker_keeps_a_matching_tree_node_dll_for_the_preload_fallback(self):
        (self.tree / "node.dll").write_bytes(b"nd")
        with mock.patch.object(self.setup.node_dll, "node_dll_is_current", return_value=True):
            res, _ = self._prepare(False, side_effect=nd.NodeDllError("no toolset"))
        self.assertIsNone(res)                                   # extension links libnode.lib
        self.assertEqual(self.build._node_dll_file, self.tree / "node.dll")      # recorded, preloaded
        with mock.patch.object(self.setup.node_dll, "node_dll_is_current", return_value=False):
            self._prepare(False, side_effect=nd.NodeDllError("no toolset"))
        self.assertIsNone(self.build._node_dll_file)

    def test_static_libnode_has_no_node_dll(self):
        self.node.kind = "static"
        res, m = self._prepare(True, side_effect=self._ok)
        self.assertIsNone(res)
        m.assert_not_called()

    # ---- _ship_node_dll: where the loader finds it ------------------------------------------
    def test_ship_bundled_copies_into_the_package(self):
        gen = self.setup.NODE_DLL_BUILD / "node.dll"
        gen.parent.mkdir(parents=True)
        gen.write_bytes(b"nd")
        self.build._node_dll_file = gen
        self.assertEqual(self.build._ship_node_dll(self.tree / "libnode.dll", self.dest, True, False), (True, None))
        self.assertEqual((self.dest / "node.dll").read_bytes(), b"nd")

    def test_ship_link_mode_records_the_tree_copy_and_removes_stale_package_copy(self):
        (self.tree / "node.dll").write_bytes(b"nd")
        (self.dest / "node.dll").write_bytes(b"stale")
        self.build._node_dll_file = self.tree / "node.dll"
        res = self.build._ship_node_dll(self.tree / "libnode.dll", self.dest, False, False)
        self.assertEqual(res, (True, str(self.tree / "node.dll")))
        self.assertFalse((self.dest / "node.dll").exists())

    def test_ship_in_place_dev_build_links_node_dll_beside_the_extension(self):
        (self.tree / "node.dll").write_bytes(b"nd")
        self.build._node_dll_file = self.tree / "node.dll"
        res = self.build._ship_node_dll(self.tree / "libnode.dll", self.dest, False, True)
        self.assertEqual(res, (True, str(self.tree / "node.dll")))
        self.assertEqual((self.dest / "node.dll").read_bytes(), b"nd")      # link (or file) beside the pyd

    def test_ship_without_node_dll_removes_a_stale_one(self):
        (self.dest / "node.dll").write_bytes(b"old")
        self.build._node_dll_file = None
        self.assertEqual(self.build._ship_node_dll(self.tree / "libnode.dll", self.dest, True, False), (False, None))
        self.assertFalse((self.dest / "node.dll").exists())


class RuntimePreloadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import load_nodebridge
        load_nodebridge.ensure_import()
        import nodebridge
        cls.nb = nodebridge

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_pre_"))
        for name, val in (("_node_dll_handle", None), ("_node_dll_path", None)):
            p = mock.patch.object(self.nb, name, val)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {}, clear=False)
        p.start()
        self.addCleanup(p.stop)
        for k in ("NODEBRIDGE_NODE_EXE", "NODE_SOURCE_DIR", "NODE_DIR"):
            os.environ.pop(k, None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _k32(self, loaded=False, ok=True):
        k = mock.Mock()
        k.GetModuleHandleW.return_value = 1234 if loaded else None
        k.LoadLibraryExW.return_value = 4321 if ok else None
        return k

    def _file(self, *parts):
        p = self.tmp.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        return p

    def test_loads_with_full_path_and_altered_search_path(self):
        f = self._file("node.dll")
        k = self._k32()
        with mock.patch.object(self.nb, "_IS_WIN", True):
            self.assertEqual(self.nb._preload_node_dll(k, [f]), str(f.resolve()))
        k.LoadLibraryExW.assert_called_once_with(str(f.resolve()), None, 0x8)
        self.assertEqual(self.nb._node_dll_handle, 4321)
        with mock.patch.object(self.nb, "_IS_WIN", True):          # second call: no reload
            self.assertEqual(self.nb._preload_node_dll(k, [f]), str(f.resolve()))
        k.LoadLibraryExW.assert_called_once()

    def test_skips_when_a_node_dll_is_already_loaded(self):
        f = self._file("node.dll")
        k = self._k32(loaded=True)
        with mock.patch.object(self.nb, "_IS_WIN", True):
            self.assertIsNone(self.nb._preload_node_dll(k, [f]))
        k.LoadLibraryExW.assert_not_called()

    def test_missing_or_failing_dll_never_raises(self):
        with mock.patch.object(self.nb, "_IS_WIN", True):
            self.assertIsNone(self.nb._preload_node_dll(self._k32(), [self.tmp / "none.dll"]))
            f = self._file("node.dll")
            self.assertIsNone(self.nb._preload_node_dll(self._k32(ok=False), [f]))
            k = self._k32()
            k.GetModuleHandleW.side_effect = OSError("boom")
            self.assertIsNone(self.nb._preload_node_dll(k, [f]))

    def test_preload_only_when_the_extension_does_not_import_node_dll(self):
        with mock.patch.object(self.nb, "_IS_WIN", True):
            for flag, want in ((True, False), (False, True)):
                with mock.patch.object(self.nb, "_rt", types.SimpleNamespace(LINKS_NODE_DLL=flag)):
                    self.assertEqual(self.nb._needs_node_dll_preload(), want)
            with mock.patch.object(self.nb, "_rt", None):
                self.assertTrue(self.nb._needs_node_dll_preload())
        with mock.patch.object(self.nb, "_IS_WIN", False):
            self.assertFalse(self.nb._needs_node_dll_preload())

    def test_not_windows_is_a_noop(self):
        with mock.patch.object(self.nb, "_IS_WIN", False):
            self.assertIsNone(self.nb._preload_node_dll(self._k32(), [self._file("node.dll")]))

    def test_bundled_only_looks_inside_the_package(self):
        self._file("tree", "out", "Release", "node.dll")
        os.environ["NODE_SOURCE_DIR"] = str(self.tmp / "tree")
        rt = types.SimpleNamespace(BUNDLED=True, NODE_DLL=str(self.tmp / "tree" / "out" / "Release" / "node.dll"))
        with mock.patch.object(self.nb, "_rt", rt):
            self.assertEqual(list(self.nb._node_dll_candidates()), [self.nb._here / "node.dll"])

    def test_link_mode_prefers_the_tree_of_node_exe_then_recorded_then_package(self):
        rec = self._file("rec", "node.dll")
        rt = types.SimpleNamespace(BUNDLED=False, NODE_DLL=str(rec))
        env_tree = self.tmp / "envtree"
        os.environ["NODE_SOURCE_DIR"] = str(env_tree)
        exe = self.tmp / "exedir" / "node.exe"
        os.environ["NODEBRIDGE_NODE_EXE"] = str(exe)
        with mock.patch.object(self.nb, "_rt", rt):
            got = list(self.nb._node_dll_candidates())
        self.assertEqual(got, [exe.parent / "node.dll",
                               env_tree / "out" / "Release" / "node.dll",
                               env_tree / "out" / "Debug" / "node.dll",
                               rec, self.nb._here / "node.dll"])


if __name__ == "__main__":
    unittest.main()
