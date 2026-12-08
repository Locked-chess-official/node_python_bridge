"""Build the forwarder `node.dll` that goes next to libnode.dll.

Why: addons built with cmake-js (e.g. zeromq) delay-load their N-API / libuv / V8 symbols from
"node.exe"; their delay-load hook first does GetModuleHandle("node.dll") / ("nw.dll") and only then
falls back to the host executable (python.exe: no such exports -> process dies). node-gyp's hook
tries libnode.dll itself, so those addons work. A module named node.dll that exports every symbol
of libnode.dll, as a *forwarder* (`name = libnode.name`), closes the gap: the loader resolves each
forwarder against the libnode.dll that is already loaded in the process (no second Node.js).

The DLL has no code, no imports and no CRT. It is generated at build time from the libnode.dll that
is actually linked/bundled:

    1. read libnode.dll's export table (pure Python)            -> node.def
         EXPORTS
             name = libnode.name [DATA]     (same layout as Node's tools/gen_node_def.cc output)
    2. cl /c empty.c                                            -> empty.obj
    3. lib /DEF:libnode.def /MACHINE:<arch> /OUT:libnode.lib    -> import library of libnode.dll
         (link.exe only accepts `name = libnode.name` when it can resolve `name`; it writes the
         forwarder into the export table but needs the symbol from an import library, exactly as
         when Node links node.exe against libnode.lib. A .def alone fails with LNK2001.)
    4. link /DLL /NOENTRY /NODEFAULTLIB /MACHINE:<arch> /DEF:node.def /OUT:node.dll
            /IMPLIB:node_fwd.lib /BREPRO /RELEASE /INCREMENTAL:NO empty.obj libnode.lib
         node_fwd.lib is the import library of node.dll: the nodebridge extension is linked against
         it instead of libnode.lib, so the extension imports node.dll (the loader brings it in, and
         through the forwarders libnode.dll) and no run-time preload is needed.

Both tools must be the ones of the TARGET architecture; see resolve_toolchain().

Environment overrides (all optional):
    NODEBRIDGE_NODE_DLL_LINK      full path of link.exe (cl.exe and lib.exe are taken from the same
                                  directory unless NODEBRIDGE_NODE_DLL_CL is set)
    NODEBRIDGE_VCVARSALL          full path of vcvarsall.bat
    NODEBRIDGE_VCVARS_ARCH        vcvarsall argument (x64, x64_x86, x64_arm64, arm64, ...)

CLI (used by CI and for debugging):
    python tools/node_dll.py resolve --arch x64           print how cl/link would be run
    python tools/node_dll.py check --arch x86              resolve and really run cl + link once
    python tools/node_dll.py build libnode.dll node.dll    generate node.dll for a libnode.dll
    python tools/node_dll.py validate node.dll libnode.dll
"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

PE_MACHINE = {"x64": 0x8664, "x86": 0x014C, "arm64": 0xAA64}
MACHINE_ARCH = {v: k for k, v in PE_MACHINE.items()}
LINK_MACHINE = {"x64": "X64", "x86": "X86", "arm64": "ARM64"}
DISABLE_ENV = "NODEBRIDGE_BUNDLE_NODE_DLL"
NODE_DLL_NAME = "node.dll"


class NodeDllError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(DISABLE_ENV, "").strip().lower() not in ("0", "false", "no", "off")


# ---------------------------------------------------------------------------
# PE parsing (no pefile)
# ---------------------------------------------------------------------------
class PEInfo:
    """Machine type, import presence and export table of a PE file."""

    def __init__(self, path: str | Path):
        d = Path(path).read_bytes()
        if d[:2] != b"MZ":
            raise ValueError(f"{path}: not a PE file")
        pe = struct.unpack_from("<I", d, 0x3C)[0]
        if d[pe:pe + 4] != b"PE\0\0":
            raise ValueError(f"{path}: bad PE signature")
        self.machine, nsec = struct.unpack_from("<HH", d, pe + 4)
        self.characteristics = struct.unpack_from("<H", d, pe + 22)[0]
        opt_size = struct.unpack_from("<H", d, pe + 20)[0]
        opt = pe + 24
        magic = struct.unpack_from("<H", d, opt)[0]
        self.entry_rva = struct.unpack_from("<I", d, opt + 16)[0]
        dd = opt + (112 if magic == 0x20B else 96)
        secs, sec_exec = [], []
        for i in range(nsec):
            base = opt + opt_size + i * 40
            vs, va, rs, rp = struct.unpack_from("<IIII", d, base + 8)
            flags = struct.unpack_from("<I", d, base + 36)[0]
            secs.append((va, max(vs, rs), rp))
            sec_exec.append(bool(flags & 0x20000000 or flags & 0x20))     # MEM_EXECUTE | CNT_CODE

        def off(rva):
            for va, size, rp in secs:
                if va <= rva < va + size:
                    return rp + (rva - va)
            return None

        def is_code(rva):
            return any(va <= rva < va + size and ex for (va, size, _rp), ex in zip(secs, sec_exec))

        def cstr(o):
            return d[o:d.index(b"\0", o)].decode("ascii", "replace")

        def ddir(i):
            return struct.unpack_from("<II", d, dd + 8 * i)

        self.has_imports = bool(ddir(1)[0]) or bool(ddir(13)[0])          # import + delay-load
        self.is_dll = bool(self.characteristics & 0x2000)
        self.exports: dict[str, str | None] = {}      # name -> forwarder string (None: real export)
        self.data_exports: set[str] = set()           # real exports that point into non-code sections
        self.ordinal_only = 0
        self.export_name = None
        exp_rva, exp_size = ddir(0)
        if exp_rva:
            o = off(exp_rva)
            (_f, _t, _ma, _mi, name_rva, _base, nfunc, nnames,
             funcs, names, ords) = struct.unpack_from("<IIHHIIIIIII", d, o)
            self.export_name = cstr(off(name_rva))
            fo, no, oo = off(funcs), off(names), off(ords)
            for i in range(nnames):
                nm = cstr(off(struct.unpack_from("<I", d, no + 4 * i)[0]))
                idx = struct.unpack_from("<H", d, oo + 2 * i)[0]
                frva = struct.unpack_from("<I", d, fo + 4 * idx)[0]
                fwd = cstr(off(frva)) if exp_rva <= frva < exp_rva + exp_size else None
                self.exports[nm] = fwd
                if fwd is None and not is_code(frva):
                    self.data_exports.add(nm)
            self.ordinal_only = nfunc - nnames

    @property
    def arch(self) -> str | None:
        return MACHINE_ARCH.get(self.machine)


# A name is written unquoted in node.def. The MSVC linker accepts C and C++ decorated names there
# (? @ $ _ letters digits, e.g. ??$MakeCheckOpString@HH@base@v8@@YAPEAV...); anything else is
# reported instead of being guessed at.
_DEF_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_?@$")


def generate_node_def(names, data_names=(), target_module: str = "libnode") -> tuple[str, list[str]]:
    """node.def text forwarding every name to `<target_module>.<name>`; returns (text, skipped).

    Exported data (vtables, `*_it` tables) gets DATA, as in Node's own gen_node_def output.
    Ordinal-only exports cannot be forwarded by name and are not part of `names`."""
    data = set(data_names)
    lines = ["LIBRARY node", "EXPORTS"]
    skipped = []
    for nm in sorted(names):
        if not nm or not all(c in _DEF_SAFE for c in nm):
            skipped.append(nm)
            continue
        lines.append(f"    {nm} = {target_module}.{nm}" + (" DATA" if nm in data else ""))
    return "\n".join(lines) + "\n", skipped


def generate_import_def(names, data_names=()) -> str:
    """libnode.def for `lib /DEF`: the import library link.exe needs to accept the forwarders."""
    data = set(data_names)
    lines = ["LIBRARY libnode.dll", "EXPORTS"]
    lines += [f"    {nm}" + (" DATA" if nm in data else "") for nm in sorted(names)]
    return "\n".join(lines) + "\n"


def node_dll_problems(node_dll: str | Path, libnode_dll: str | Path, arch: str | None = None) -> list[str]:
    """Why node_dll is not a correct forwarder for libnode_dll (empty list: it is)."""
    ln, nd = PEInfo(libnode_dll), PEInfo(node_dll)
    arch = arch or ln.arch
    problems = []
    if nd.machine != ln.machine or (arch and nd.machine != PE_MACHINE[arch]):
        problems.append(f"machine 0x{nd.machine:04x} does not match libnode.dll 0x{ln.machine:04x}"
                        + (f" / {arch}" if arch else ""))
    if not nd.is_dll:
        problems.append("not a DLL")
    if nd.has_imports:
        problems.append("has an import directory (it must import nothing)")
    if nd.entry_rva:
        problems.append(f"has an entry point 0x{nd.entry_rva:x}")
    want, got = set(ln.exports), set(nd.exports)
    if want != got:
        miss, extra = sorted(want - got), sorted(got - want)
        problems.append(f"export names differ from libnode.dll: {len(miss)} missing {miss[:3]}, "
                        f"{len(extra)} extra {extra[:3]}")
    bad = sorted(n for n, f in nd.exports.items() if f != f"libnode.{n}")
    if bad:
        problems.append(f"{len(bad)} exports are not forwarders to libnode.<same name>, e.g. {bad[:3]} -> "
                        f"{[nd.exports[b] for b in bad[:3]]}")
    if nd.ordinal_only:
        problems.append(f"{nd.ordinal_only} ordinal-only exports")
    return problems


def validate_node_dll(node_dll, libnode_dll, arch: str | None = None) -> dict:
    problems = node_dll_problems(node_dll, libnode_dll, arch)
    if problems:
        raise NodeDllError(f"{node_dll}: invalid node.dll: " + "; ".join(problems))
    ln = PEInfo(libnode_dll)
    return {"exports": len(ln.exports), "data_exports": len(ln.data_exports),
            "libnode_ordinal_only_skipped": ln.ordinal_only}


def node_dll_is_current(node_dll: str | Path, libnode_dll: str | Path) -> bool:
    """True if node_dll exists and already forwards exactly libnode_dll's export set (so it need
    not be regenerated)."""
    try:
        return Path(node_dll).is_file() and not node_dll_problems(node_dll, libnode_dll)
    except (OSError, ValueError, struct.error):
        return False


# ---------------------------------------------------------------------------
# Toolchain of the TARGET architecture
# ---------------------------------------------------------------------------
# vcvarsall.bat argument: <host>_<target>, or just <target> for a native build
VCVARS_ARG = {
    ("x64", "x64"): "x64", ("x64", "x86"): "x64_x86", ("x64", "arm64"): "x64_arm64",
    ("arm64", "arm64"): "arm64", ("arm64", "x64"): "arm64_x64", ("arm64", "x86"): "arm64_x86",
    ("x86", "x86"): "x86", ("x86", "x64"): "x86_x64", ("x86", "arm64"): "x86_arm64",
}
HOST_DIR = {"x64": "Hostx64", "x86": "Hostx86", "arm64": "Hostarm64"}
# Variables that make vcvarsall believe a (possibly different) toolset is already active; they are
# removed before the build script runs so that it always initialises a fresh environment.
_VC_ENV_PREFIXES = ("VSCMD_", "__VSCMD", "VCINSTALLDIR", "VCTOOLS", "VCIDE", "VSINSTALLDIR",
                    "VISUALSTUDIOVERSION", "WINDOWSSDK", "UCRTVERSION", "UNIVERSALCRTSDK",
                    "DEVENVDIR", "FRAMEWORK")
_VC_ENV_EXACT = ("INCLUDE", "LIB", "LIBPATH", "EXTERNAL_INCLUDE")


def host_arch() -> str:
    """Architecture of the machine (not of this possibly emulated / 32-bit Python)."""
    m = (os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE")
         or platform.machine()).lower()
    if m in ("arm64", "aarch64"):
        return "arm64"
    if m in ("x86", "i386", "i686"):
        return "x86"
    return "x64"


def _vswhere() -> str | None:
    for pf in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if pf:
            p = Path(pf) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
            if p.is_file():
                return str(p)
    return shutil.which("vswhere")


def vs_installations() -> list[Path]:
    """Visual Studio installations (newest first) according to vswhere."""
    exe = _vswhere()
    if not exe:
        return []
    try:
        out = subprocess.check_output([exe, "-all", "-products", "*", "-prerelease", "-sort",
                                       "-property", "installationPath"],
                                      stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    return [Path(line.strip()) for line in out.decode("utf-8", "replace").splitlines() if line.strip()]


def toolset_bin_dirs(install: Path, host: str, target: str) -> list[Path]:
    """VC\\Tools\\MSVC\\<ver>\\bin\\Host<host>\\<target> dirs that hold cl.exe + link.exe, newest first."""
    base = install / "VC" / "Tools" / "MSVC"
    out = []
    if base.is_dir():
        for ver in sorted((p for p in base.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True):
            d = ver / "bin" / HOST_DIR[host] / target
            if all((d / t).is_file() for t in ("link.exe", "cl.exe", "lib.exe")):
                out.append(d)
    return out


def _loaded_vcvars_dir(arch: str) -> Path | None:
    """bin dir of the toolset a vcvars environment *already loaded in this process* provides for
    `arch` (VSCMD_ARG_TGT_ARCH must match); None otherwise. PATH is not consulted."""
    tgt = (os.environ.get("VSCMD_ARG_TGT_ARCH") or "").lower()
    tools = os.environ.get("VCToolsInstallDir")
    if not tools or tgt != arch:
        return None
    host = (os.environ.get("VSCMD_ARG_HOST_ARCH") or host_arch()).lower()
    if host not in HOST_DIR:
        return None
    d = Path(tools) / "bin" / HOST_DIR[host] / arch
    return d if all((d / t).is_file() for t in ("link.exe", "cl.exe", "lib.exe")) else None


def resolve_toolchain(arch: str) -> dict:
    """How to run cl.exe and link.exe for TARGET architecture `arch`:

      override   NODEBRIDGE_NODE_DLL_LINK / NODEBRIDGE_VCVARSALL given
      loaded     a vcvars environment for exactly this target is already loaded (VCINSTALLDIR,
                 VCToolsInstallDir, VSCMD_ARG_TGT_ARCH): its tool directory is used by full path
      vcvarsall  vswhere -> VC\\Auxiliary\\Build\\vcvarsall.bat <host>_<target> (x64, x64_x86,
                 x64_arm64, arm64, ...) of a Visual Studio that has this toolset installed
      direct     VC\\Tools\\MSVC\\<ver>\\bin\\Host<host>\\<target>\\{cl,link,lib}.exe by full path

    A link.exe that merely happens to be on PATH is never used (Git for Windows ships a coreutils
    link.exe). Raises NodeDllError with what was searched when nothing is found."""
    host = host_arch()
    ov_link = os.environ.get("NODEBRIDGE_NODE_DLL_LINK")
    if ov_link:
        link = Path(ov_link)
        cl = Path(os.environ.get("NODEBRIDGE_NODE_DLL_CL") or (link.parent / "cl.exe"))
        lib = link.parent / "lib.exe"
        for f in (link, cl, lib):
            if not f.is_file():
                raise NodeDllError(f"{f} does not exist (NODEBRIDGE_NODE_DLL_LINK / _CL)")
        return {"kind": "override", "link": str(link), "cl": str(cl), "lib": str(lib)}
    arg = os.environ.get("NODEBRIDGE_VCVARS_ARCH") or VCVARS_ARG.get((host, arch))
    if not arg:
        raise NodeDllError(f"no vcvarsall argument for host {host} / target {arch}")
    ov_vc = os.environ.get("NODEBRIDGE_VCVARSALL")
    if ov_vc:
        if not Path(ov_vc).is_file():
            raise NodeDllError(f"NODEBRIDGE_VCVARSALL={ov_vc} does not exist")
        return {"kind": "vcvarsall", "vcvarsall": ov_vc, "arg": arg}
    loaded = _loaded_vcvars_dir(arch)
    if loaded:
        return {"kind": "loaded", "link": str(loaded / "link.exe"), "cl": str(loaded / "cl.exe"),
                "lib": str(loaded / "lib.exe")}
    searched = []
    installs = vs_installations()
    # native host first; an ARM64 machine may only have the x64-hosted cross tools (run emulated)
    hosts = [host] + (["x64"] if host == "arm64" else [])
    for h in hosts:
        harg = os.environ.get("NODEBRIDGE_VCVARS_ARCH") or VCVARS_ARG.get((h, arch))
        if not harg:
            continue
        for inst in installs:
            searched.append(f"{inst} (Host{h})")
            vc = inst / "VC" / "Auxiliary" / "Build" / "vcvarsall.bat"
            if vc.is_file() and toolset_bin_dirs(inst, h, arch):
                return {"kind": "vcvarsall", "vcvarsall": str(vc), "arg": harg}
    for h in hosts:
        for inst in installs:
            dirs = toolset_bin_dirs(inst, h, arch)
            if dirs:
                return {"kind": "direct", "link": str(dirs[0] / "link.exe"), "cl": str(dirs[0] / "cl.exe"),
                        "lib": str(dirs[0] / "lib.exe")}
    comp = "Microsoft.VisualStudio.Component.VC.Tools." + ("ARM64" if arch == "arm64" else "x86.x64")
    raise NodeDllError(
        f"no Visual C++ toolset for host {host} -> target {arch} found (Visual Studio installations "
        f"searched via vswhere: {', '.join(searched) or 'none, or vswhere is missing'}). Install the MSVC "
        f"build tools for {arch} (component {comp}) or set NODEBRIDGE_VCVARSALL / NODEBRIDGE_VCVARS_ARCH "
        f"/ NODEBRIDGE_NODE_DLL_LINK. Use NODEBRIDGE_BUNDLE_NODE_DLL=0 to build without node.dll.")


def clean_vc_env() -> dict:
    """The current environment without half-initialised Visual Studio state."""
    return {k: v for k, v in os.environ.items()
            if k.upper() not in _VC_ENV_EXACT and not k.upper().startswith(_VC_ENV_PREFIXES)}


def _run_build_script(tc: dict, arch: str, work: Path, def_text: str, import_def: str) -> str:
    (work / "node.def").write_text(def_text, encoding="ascii")
    (work / "libnode.def").write_text(import_def, encoding="ascii")
    (work / "empty.c").write_text("/* node.dll is an export-forwarder only: no code */\n"
                                  "typedef int nodebridge_node_dll_empty_unit;\n", encoding="ascii")
    # /Zl: no default-library directive, /NODEFAULTLIB + /NOENTRY: no CRT, no entry point, no imports.
    # /IMPLIB: node_fwd.lib, the import library the extension links against. /BREPRO on both tools: deterministic output. /RELEASE: checksum.
    cl_args = "/nologo /c /Zl /GS- /Brepro empty.c"
    lib_args = f"/nologo /DEF:libnode.def /MACHINE:{LINK_MACHINE[arch]} /OUT:libnode.lib"
    link_args = (f"/nologo /DLL /NOENTRY /NODEFAULTLIB /INCREMENTAL:NO /RELEASE /BREPRO "
                 f"/MACHINE:{LINK_MACHINE[arch]} /DEF:node.def /IMPLIB:node_fwd.lib /OUT:node.dll empty.obj libnode.lib")
    lines = ["@echo off"]
    if tc["kind"] == "vcvarsall":
        lines += [f'call "{tc["vcvarsall"]}" {tc["arg"]} >nul', "if errorlevel 1 exit /b 101"]
        cl, link, lib = "cl", "link", "lib"
    else:
        cl, link, lib = f'"{tc["cl"]}"', f'"{tc["link"]}"', f'"{tc["lib"]}"'
    lines += ["where cl lib link" if tc["kind"] == "vcvarsall" else "rem direct tools",
              f"{cl} {cl_args}", "if errorlevel 1 exit /b 102",
              f"{lib} {lib_args}", "if errorlevel 1 exit /b 104",
              f"{link} {link_args}", "if errorlevel 1 exit /b 103"]
    script = work / "build_node_dll.cmd"
    script.write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
    for stale in ("node.dll", "empty.obj", "node.lib", "node.exp", "libnode.lib", "libnode.exp", "node_fwd.lib"):
        (work / stale).unlink(missing_ok=True)
    # vcvarsall: scrub half-initialised VS state; loaded/direct/override: full paths, env untouched
    env = clean_vc_env() if tc["kind"] == "vcvarsall" else None
    r = subprocess.run(["cmd", "/d", "/c", str(script)], cwd=work, env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    log = r.stdout or ""
    if r.returncode != 0 or not (work / "node.dll").is_file():
        stage = {101: "vcvarsall.bat", 102: "cl", 103: "link", 104: "lib"}.get(r.returncode, f"exit code {r.returncode}")
        head = "\n".join(log.splitlines()[:25])
        raise NodeDllError(f"building node.dll failed at {stage} (toolchain {tc}):\n{head}")
    return log


def link_node_dll(names, data_names, arch: str, work: Path, out_dll: Path, out_implib: Path | None = None) -> dict:
    """Link a forwarder node.dll for `arch` exporting `names` -> out_dll (and its import library
    node_fwd.lib -> out_implib when given)."""
    if os.name != "nt":
        raise NodeDllError("node.dll can only be built on Windows (MSVC cl / link)")
    text, skipped = generate_node_def(names, data_names)
    if skipped:
        raise NodeDllError(f"{len(skipped)} libnode.dll exports cannot be written to node.def: {skipped[:5]}")
    work.mkdir(parents=True, exist_ok=True)
    tc = resolve_toolchain(arch)
    where = tc.get("vcvarsall") or tc.get("link")
    print(f"[nodebridge] building node.dll ({arch}): {tc['kind']} {where} {tc.get('arg', '')}".rstrip())
    _run_build_script(tc, arch, work, text, generate_import_def(names, data_names))
    out_dll.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_dll.with_name(out_dll.name + ".tmp")
    shutil.copy2(work / "node.dll", tmp)
    os.replace(tmp, out_dll)
    if out_implib is not None:
        if not (work / "node_fwd.lib").is_file():
            raise NodeDllError("the linker did not write the import library node_fwd.lib")
        out_implib.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(work / "node_fwd.lib", out_implib)
    return {"toolchain": tc["kind"], "vcvars_arg": tc.get("arg"), "def_exports": text.count("\n") - 2}


def build_node_dll(libnode_dll: str | Path, out_dll: str | Path, work: Path | None = None,
                   implib: str | Path | None = None) -> dict:
    """Generate node.dll (and, with `implib`, its import library) for libnode_dll (machine type,
    export set) and validate it."""
    libnode_dll, out_dll = Path(libnode_dll), Path(out_dll)
    implib = Path(implib) if implib else None
    ln = PEInfo(libnode_dll)
    if ln.arch is None:
        raise NodeDllError(f"{libnode_dll}: unsupported machine type 0x{ln.machine:04x}")
    if not ln.exports:
        raise NodeDllError(f"{libnode_dll} has no named exports")
    tmp = None
    if work is None:
        tmp = tempfile.TemporaryDirectory(prefix="nodebridge-node-dll-")
        work = Path(tmp.name)
    try:
        info = link_node_dll(ln.exports, ln.data_exports, ln.arch, work, out_dll, implib)
    finally:
        if tmp is not None:
            tmp.cleanup()
    try:
        info.update(validate_node_dll(out_dll, libnode_dll, ln.arch))
    except NodeDllError:
        out_dll.unlink(missing_ok=True)
        if implib:
            implib.unlink(missing_ok=True)
        raise
    if implib:
        info["implib"] = str(implib)
    info["size"] = out_dll.stat().st_size
    return info


def ensure_node_dll(libnode_dll: str | Path, node_dll: str | Path, implib: str | Path | None = None,
                    work: Path | None = None) -> tuple[str, dict]:
    """Make node_dll a valid forwarder for libnode_dll. Returns ('current'|'built', info).

    Without `implib` an existing node.dll that already forwards exactly libnode_dll's export set
    (compared by parsing both export tables) is kept and nothing is linked; a missing or stale one
    is rebuilt. With `implib` (the import library the extension is linked against) the forwarder
    is always linked in a scratch directory to produce node_fwd.lib; node_dll itself is only
    replaced when it is missing or stale."""
    node_dll = Path(node_dll)
    current = node_dll_is_current(node_dll, libnode_dll)
    if implib is None:
        if current:
            ln = PEInfo(libnode_dll)
            return "current", {"exports": len(ln.exports), "size": node_dll.stat().st_size}
        return "built", build_node_dll(libnode_dll, node_dll)
    implib = Path(implib)
    tmp = tempfile.TemporaryDirectory(prefix="nodebridge-node-dll-") if work is None else None
    scratch = Path(tmp.name) if tmp else Path(work)
    try:
        fresh = scratch / "out" / "node.dll"
        info = build_node_dll(libnode_dll, fresh, scratch / "link", implib)
        if current:
            info["size"] = node_dll.stat().st_size
            return "current", info
        node_dll.parent.mkdir(parents=True, exist_ok=True)
        t = node_dll.with_name(node_dll.name + ".tmp")
        shutil.copy2(fresh, t)
        os.replace(t, node_dll)
        return "built", info
    finally:
        if tmp is not None:
            tmp.cleanup()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("resolve", "check"):
        p = sub.add_parser(name)
        p.add_argument("--arch", choices=sorted(PE_MACHINE), required=True)
    p = sub.add_parser("build")
    p.add_argument("libnode")
    p.add_argument("out")
    p = sub.add_parser("validate")
    p.add_argument("node_dll")
    p.add_argument("libnode")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "resolve":
            print(resolve_toolchain(a.arch))
        elif a.cmd == "check":
            # link a tiny forwarder for the arch with the real tools: proves the environment
            with tempfile.TemporaryDirectory(prefix="nodebridge-node-dll-check-") as td:
                out = Path(td) / "node.dll"
                link_node_dll({"napi_create_function": None, "uv_loop_init": None}, (), a.arch, Path(td), out)
                got = PEInfo(out)
                if got.arch != a.arch or got.has_imports:
                    raise NodeDllError(f"check produced a {got.arch} DLL, imports={got.has_imports}")
                print(f"OK: linked a {got.arch} forwarder DLL ({out.stat().st_size} bytes, no imports)")
        elif a.cmd == "build":
            print(build_node_dll(a.libnode, a.out))
        else:
            print(validate_node_dll(a.node_dll, a.libnode))
    except NodeDllError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main())
