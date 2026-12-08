"""Locate the Node.js headers and the *library* form of Node.js (libnode).

The Python extension embeds Node.js, so it needs node.h/v8.h/uv.h and a
libnode to link against -- the plain `node` executable is not enough.

Windows
    The official installer only ships node.exe, so a shared libnode.dll is needed.
    Prebuilt trees are published at Locked-chess-official/windows_node_build
    (tools/fetch_libnode.py; default tag v26.14.0). A local `vcbuild.bat release
    <arch> dll` source tree still works. Lookup order:
      1. NODE_LIBRARY (+ NODE_INCLUDE_DIR)          explicit files
      2. NODE_SOURCE_DIR / NODE_DIR                 source / trimmed tree with out\\Release
      3. common source checkouts: ~/node, ~/node24, ~/node-src, ../node, ...
      4. auto-fetch a prebuilt tree into build/libnode-prebuilt/ (unless
         NODEBRIDGE_FETCH_LIBNODE=0). NODEBRIDGE_LIBNODE_TAG / _URL / _REPO or
         NODEBRIDGE_FETCH_LIBNODE=1 force a fetch even if a checkout exists.

Linux / macOS
      1. NODE_LIBRARY (+ NODE_INCLUDE_DIR)          explicit files
      2. NODE_SOURCE_DIR / NODE_DIR                 out/Release: libnode.so.<ABI>,
                                                    libnode.<ABI>.dylib or libnode.a
      3. pkg-config (libnode / node)
      4. library directories: <prefix of `node`>/lib, sys LIBDIR, /usr/local/lib,
         /usr/lib, /usr/lib64, /usr/lib/<multiarch>, Homebrew, plus `ldconfig -p`.
         Shared libnode.so* / libnode*.dylib is preferred (most distros ship it,
         e.g. Debian/Ubuntu libnode-dev); libnode.a is used when no shared
         library exists or NODE_PREFER_STATIC=1.
    Headers come from the source tree, <prefix>/include/node, /usr/include/node,
    or the node-gyp header cache; when several exist the ones whose
    NODE_MODULE_VERSION matches the library soname are chosen.

Run `python find_node.py` to see what would be used.
"""
from __future__ import annotations

import ast
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
from dataclasses import dataclass, field, asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"


class NodeNotFound(RuntimeError):
    pass


@dataclass
class NodeConfig:
    kind: str                      # "shared" | "static"
    library: str                   # libnode.lib / libnode.so.X / libnode.dylib / libnode.a
    include_dirs: list[str]
    runtime_files: list[str] = field(default_factory=list)   # files to ship next to the module
    extra_libraries: list[str] = field(default_factory=list) # extra static archives
    library_dirs: list[str] = field(default_factory=list)
    defines: list[tuple[str, str | None]] = field(default_factory=list)
    node_version: str | None = None
    module_version: int | None = None
    source: str = ""               # how it was found

    def to_dict(self):
        return asdict(self)


# ---------------------------------------------------------------------------
# headers / config helpers
# ---------------------------------------------------------------------------
def _read_version(include_dirs) -> tuple[str | None, int | None]:
    for d in include_dirs:
        f = Path(d) / "node_version.h"
        if f.exists():
            text = f.read_text(errors="replace")
            def g(name):
                m = re.search(rf"#define\s+{name}\s+(\d+)", text)
                return m.group(1) if m else None
            ver = None
            if g("NODE_MAJOR_VERSION"):
                ver = f"{g('NODE_MAJOR_VERSION')}.{g('NODE_MINOR_VERSION')}.{g('NODE_PATCH_VERSION')}"
            nmv = g("NODE_MODULE_VERSION")
            return ver, int(nmv) if nmv else None
    return None, None


def _load_config_gypi(path: Path) -> dict:
    try:
        text = path.read_text(errors="replace")
        text = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        return ast.literal_eval(text)
    except Exception:
        return {}


def _v8_defines(config: dict) -> list[tuple[str, str | None]]:
    """Defines that must match the V8 build (same logic as node's common.gypi)."""
    v = config.get("variables", {}) if config else {}
    defs: list[tuple[str, str | None]] = []
    def on(key):
        return str(v.get(key, 0)).lower() in ("1", "true")
    if on("v8_enable_pointer_compression"):
        defs.append(("V8_COMPRESS_POINTERS", "1"))
        if on("v8_enable_pointer_compression_shared_cage"):
            defs.append(("V8_COMPRESS_POINTERS_IN_SHARED_CAGE", "1"))
    if on("v8_enable_31bit_smis_on_64bit_arch"):
        defs.append(("V8_31BIT_SMIS_ON_64BIT_ARCH", "1"))
    if on("v8_enable_sandbox"):
        defs.append(("V8_ENABLE_SANDBOX", "1"))
    if on("v8_enable_extensible_ro_snapshot"):
        defs.append(("V8_ENABLE_EXTENSIBLE_RO_SNAPSHOT", "1"))
    return defs


def _headers_ok(dirs) -> bool:
    names = {"node.h", "v8.h", "uv.h"}
    found = {n for n in names for d in dirs if (Path(d) / n).exists()}
    return found == names


def _source_headers(root: Path) -> list[str]:
    return [str(root / "src"), str(root / "deps" / "v8" / "include"), str(root / "deps" / "uv" / "include")]


def _installed_headers(inc: Path) -> list[str]:
    # <prefix>/include/node normally contains node.h, v8.h and uv.h. Distro
    # packages (e.g. Debian's libnode-dev) take uv.h from the system libuv
    # headers instead, so look for it next to the node include dir.
    dirs = [str(inc)]
    if not (inc / "uv.h").exists():
        for d in (inc.parent, Path("/usr/include"), Path("/usr/local/include"),
                  Path("/opt/homebrew/include")):
            if (d / "uv.h").exists():
                dirs.append(str(d))
                break
    return dirs


def _finish(cfg: NodeConfig, config_gypi: Path | None) -> NodeConfig:
    if config_gypi is None:
        for d in cfg.include_dirs:
            for cand in (Path(d) / "config.gypi", Path(d).parent / "config.gypi"):
                if cand.exists():
                    config_gypi = cand
                    break
            if config_gypi:
                break
    cfg.defines = _v8_defines(_load_config_gypi(config_gypi)) if config_gypi else []
    cfg.node_version, cfg.module_version = _read_version(cfg.include_dirs)
    return cfg


def _explicit() -> NodeConfig | None:
    lib = os.environ.get("NODE_LIBRARY")
    if not lib:
        return None
    lib_p = Path(lib)
    if not lib_p.exists():
        raise NodeNotFound(f"NODE_LIBRARY={lib} does not exist")
    inc = os.environ.get("NODE_INCLUDE_DIR")
    if inc:
        dirs = [d for d in inc.split(os.pathsep) if d]
        if len(dirs) == 1 and (Path(dirs[0]) / "src" / "node.h").exists():
            dirs = _source_headers(Path(dirs[0]))
    else:
        cands = _header_candidates()
        dirs = _installed_headers(cands[0]) if cands else []
    if not _headers_ok(dirs):
        raise NodeNotFound(f"node.h/v8.h/uv.h not found in NODE_INCLUDE_DIR={dirs}")
    kind = "static" if lib_p.suffix in (".a",) else "shared"
    runtime = []
    if IS_WIN:
        dll = Path(os.environ.get("NODE_DLL", lib_p.with_suffix(".dll")))
        if not dll.exists():
            raise NodeNotFound(f"{dll} not found (set NODE_DLL to the libnode.dll path)")
        runtime = [str(dll)]
    return _finish(NodeConfig(kind, str(lib_p), dirs, runtime_files=runtime,
                              library_dirs=[str(lib_p.parent)], source="NODE_LIBRARY"), None)


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------
def windows_shared_tree_available() -> bool:
    """True if an explicit NODE_LIBRARY / NODE_SOURCE_DIR / local checkout already has libnode.dll."""
    if not IS_WIN:
        return False
    if os.environ.get("NODE_LIBRARY"):
        return Path(os.environ["NODE_LIBRARY"]).exists()
    for root in _source_roots():
        for build in ("Release", "Debug"):
            out = root / "out" / build
            if ((out / "libnode.dll").exists() and (out / "libnode.lib").exists()
                    and (root / "src" / "node.h").exists()):
                return True
    return False


def _maybe_fetch_prebuilt() -> Path | None:
    """Download a trimmed prebuilt tree when no local shared libnode is available (Windows)."""
    tools = Path(__file__).resolve().parent / "tools"
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    try:
        import fetch_libnode
    except ImportError:
        return None
    if fetch_libnode.fetch_disabled():
        return None
    if windows_shared_tree_available() and not fetch_libnode.explicitly_requested():
        return None
    dest = Path(__file__).resolve().parent / "build" / "libnode-prebuilt"
    return fetch_libnode.fetch(dest)


def _source_roots() -> list[Path]:
    roots = []
    for var in ("NODE_SOURCE_DIR", "NODE_DIR"):
        if os.environ.get(var):
            roots.append(Path(os.environ[var]))
    if roots:
        return roots
    home = Path.home()
    for name in ("node", "node24", "node-src", "nodejs", "node-source"):
        roots += [home / name, ROOT.parent / name, ROOT / "third_party" / name]
    return [r for r in roots if (r / "src" / "node.h").exists()]


def _windows_from_tree(root: Path, problems: list[str]) -> NodeConfig | None:
    if not (root / "src" / "node.h").exists():
        problems.append(f"{root}: not a Node.js source tree (src/node.h missing)")
        return None
    for build in ("Release", "Debug"):
        out = root / "out" / build
        dll, lib = out / "libnode.dll", out / "libnode.lib"
        if dll.exists() and lib.exists():
            inc = _source_headers(root)
            if not _headers_ok(inc):
                problems.append(f"{root}: headers incomplete")
                continue
            return _finish(NodeConfig("shared", str(lib), inc, runtime_files=[str(dll)],
                                      library_dirs=[str(out)], source=f"source tree {root}"),
                           root / "config.gypi")
        if out.exists():
            problems.append(
                f"{out}: no libnode.dll/libnode.lib -- this is not a shared build. "
                f"Rebuild with:  cd {root} && vcbuild.bat release x64 dll")
    return None


def find_windows() -> NodeConfig:
    explicit = _explicit()
    if explicit:
        return explicit
    problems: list[str] = []

    def try_fetch() -> NodeConfig | None:
        try:
            fetched = _maybe_fetch_prebuilt()
        except SystemExit as e:
            problems.append(str(e) or "prebuilt libnode fetch failed")
            return None
        return _windows_from_tree(fetched, problems) if fetched else None

    # An explicit NODE_SOURCE_DIR / NODE_DIR always wins.
    if os.environ.get("NODE_SOURCE_DIR") or os.environ.get("NODE_DIR"):
        for root in _source_roots():
            cfg = _windows_from_tree(root, problems)
            if cfg:
                return cfg
    else:
        # NODEBRIDGE_LIBNODE_TAG / _URL / FETCH=1: prefer the prebuilt tree over ~/node*.
        tools = Path(__file__).resolve().parent / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
        try:
            import fetch_libnode
            prefer_prebuilt = fetch_libnode.explicitly_requested()
        except ImportError:
            prefer_prebuilt = False
        if prefer_prebuilt:
            cfg = try_fetch()
            if cfg:
                return cfg
        for root in _source_roots():
            cfg = _windows_from_tree(root, problems)
            if cfg:
                return cfg
        cfg = try_fetch()
        if cfg:
            return cfg
    hint = (
        "On Windows, nodebridge needs a shared libnode.dll. Either:\n"
        "  * let tools/fetch_libnode.py download a prebuilt tree from\n"
        "    https://github.com/Locked-chess-official/windows_node_build/releases\n"
        "    (default tag v26.14.0; override with NODEBRIDGE_LIBNODE_TAG / _URL), or\n"
        "  * build from source:  git clone https://github.com/nodejs/node && "
        "cd node && vcbuild.bat release x64 dll\n"
        "    then set NODE_SOURCE_DIR=<that directory>.\n"
        "NODEBRIDGE_FETCH_LIBNODE=0 disables the automatic download."
    )
    raise NodeNotFound("libnode.dll not found.\n" + "\n".join("  " + p for p in problems) + "\n" + hint)


# ---------------------------------------------------------------------------
# Linux / macOS
# ---------------------------------------------------------------------------
_SHARED_PATTERNS = ["libnode.dylib", "libnode.*.dylib"] if IS_MAC else ["libnode.so", "libnode.so.*"]


def _node_exe_info():
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        return None, None
    try:
        out = subprocess.check_output([node, "-p", "JSON.stringify({p: process.execPath, v: process.version, c: process.config})"],
                                      stderr=subprocess.DEVNULL, timeout=30)
        info = json.loads(out)
        return Path(info["p"]).resolve(), info
    except Exception:
        return Path(node).resolve(), None


def _lib_dirs() -> list[Path]:
    dirs: list[Path] = []
    exe, _ = _node_exe_info()
    if exe:
        dirs.append(exe.parent.parent / "lib")
    for var in ("LIBDIR", "LIBPL"):
        v = sysconfig.get_config_var(var)
        if v:
            dirs.append(Path(v))
    multiarch = sysconfig.get_config_var("MULTIARCH")
    std = ["/usr/local/lib", "/usr/lib", "/usr/lib64", "/lib", "/lib64"]
    if multiarch:
        std += [f"/usr/lib/{multiarch}", f"/lib/{multiarch}", f"/usr/local/lib/{multiarch}"]
    if IS_MAC:
        std += ["/opt/homebrew/lib", "/opt/homebrew/opt/node/lib", "/usr/local/opt/node/lib",
                "/opt/homebrew/opt/libnode/lib", "/usr/local/opt/libnode/lib"]
    dirs += [Path(p) for p in std]
    for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "LIBRARY_PATH"):
        dirs += [Path(p) for p in os.environ.get(var, "").split(os.pathsep) if p]
    # ldconfig cache (Linux)
    if not IS_MAC and (shutil.which("ldconfig") or Path("/sbin/ldconfig").exists()):
        try:
            out = subprocess.check_output([shutil.which("ldconfig") or "/sbin/ldconfig", "-p"],
                                          stderr=subprocess.DEVNULL, text=True, timeout=30)
            for line in out.splitlines():
                m = re.search(r"libnode\.so[^\s]*\s.*=>\s*(\S+)", line)
                if m:
                    dirs.append(Path(m.group(1)).parent)
        except Exception:
            pass
    seen, result = set(), []
    for d in dirs:
        try:
            key = d.resolve()
        except OSError:
            continue
        if key not in seen and d.is_dir():
            seen.add(key)
            result.append(d)
    return result


def _header_candidates() -> list[Path]:
    cands: list[Path] = []
    exe, info = _node_exe_info()
    if exe:
        cands.append(exe.parent.parent / "include" / "node")
    cands += [Path(p) for p in ("/usr/local/include/node", "/usr/include/node",
                                "/opt/homebrew/include/node", "/usr/include/nodejs/src")]
    ver = info.get("v", "").lstrip("v") if info else ""
    caches = [Path.home() / ".cache" / "node-gyp", Path.home() / "Library" / "Caches" / "node-gyp",
              Path(os.environ.get("LOCALAPPDATA", "")) / "node-gyp" / "Cache"]
    for c in caches:
        if ver and (c / ver / "include" / "node").exists():
            cands.append(c / ver / "include" / "node")
        cands += sorted(c.glob("*/include/node"), reverse=True) if c.exists() else []
    return [c for c in cands if _headers_ok(_installed_headers(c))]


def _soname_abi(lib: Path) -> int | None:
    m = re.search(r"libnode\.(?:so\.)?(\d+)(?:\.dylib)?$", lib.name)
    if m:
        return int(m.group(1))
    try:
        real = lib.resolve()
        if real != lib:
            return _soname_abi(real)
    except OSError:
        pass
    return None


def _pick_headers(abi: int | None) -> list[str] | None:
    cands = _header_candidates()
    if abi is not None:
        for c in cands:
            if _read_version([c])[1] == abi:
                return _installed_headers(c)
    return _installed_headers(cands[0]) if cands else None


def _static_deps(out_dir: Path) -> list[str]:
    """All static archives of a node build except libnode.a itself and test-only libs."""
    skip = re.compile(r"(gtest|gmock|test|fuzz|bench|cctest|embedtest)", re.I)
    libs = []
    for p in sorted(out_dir.rglob("*.a")):
        if p.name == "libnode.a" or skip.search(p.name):
            continue
        libs.append(str(p))
    return libs


def find_unix() -> NodeConfig:
    explicit = _explicit()
    if explicit:
        return explicit
    prefer_static = os.environ.get("NODE_PREFER_STATIC", "") not in ("", "0")

    # 2. source tree
    for root in _source_roots():
        if not (root / "src" / "node.h").exists():
            continue
        inc = _source_headers(root)
        for build in ("Release", "Debug"):
            out = root / "out" / build
            if not out.exists():
                continue
            shared = []
            for pat in _SHARED_PATTERNS:
                shared += [Path(p) for p in glob.glob(str(out / pat))]
                shared += [Path(p) for p in glob.glob(str(out / "lib" / pat))]
                shared += [Path(p) for p in glob.glob(str(out / "lib.target" / pat))]
                shared += [Path(p) for p in glob.glob(str(out / "obj.target" / pat))]
            static = [p for p in (out / "libnode.a", out / "obj.target" / "libnode.a",
                                  out / "obj" / "libnode.a") if p.exists()]
            if shared and not (prefer_static and static):
                lib = sorted(shared, key=lambda p: len(p.name), reverse=True)[0]
                return _finish(NodeConfig("shared", str(lib), inc, library_dirs=[str(lib.parent)],
                                          runtime_files=[str(lib)], source=f"source tree {root}"),
                               root / "config.gypi")
            if static:
                return _finish(NodeConfig("static", str(static[0]), inc,
                                          extra_libraries=_static_deps(out),
                                          library_dirs=[str(out)], source=f"source tree {root}"),
                               root / "config.gypi")

    # 3. pkg-config
    if shutil.which("pkg-config"):
        for name in ("libnode", "node"):
            try:
                cflags = subprocess.check_output(["pkg-config", "--cflags-only-I", name], text=True,
                                                 stderr=subprocess.DEVNULL).split()
                libdir = subprocess.check_output(["pkg-config", "--variable=libdir", name], text=True,
                                                 stderr=subprocess.DEVNULL).strip()
            except Exception:
                continue
            inc = [c[2:] for c in cflags if c.startswith("-I")]
            libs = []
            for pat in _SHARED_PATTERNS + ["libnode.a"]:
                libs += sorted(Path(libdir).glob(pat))
            if libs and _headers_ok(inc):
                lib = libs[0]
                kind = "static" if lib.suffix == ".a" else "shared"
                return _finish(NodeConfig(kind, str(lib), inc, library_dirs=[libdir],
                                          source=f"pkg-config {name}"), None)

    # 4. library directory scan
    shared_found: list[Path] = []
    static_found: list[Path] = []
    for d in _lib_dirs():
        for pat in _SHARED_PATTERNS:
            shared_found += sorted(d.glob(pat))
        if (d / "libnode.a").exists():
            static_found.append(d / "libnode.a")
    candidates = []
    if not prefer_static:
        candidates += [("shared", p) for p in shared_found]
    candidates += [("static", p) for p in static_found]
    if prefer_static:
        candidates += [("shared", p) for p in shared_found]
    for kind, lib in candidates:
        abi = _soname_abi(lib) if kind == "shared" else None
        inc = _pick_headers(abi)
        if not inc:
            continue
        return _finish(NodeConfig(kind, str(lib), inc, library_dirs=[str(lib.parent)],
                                  source=f"library search ({lib.parent})"), None)

    seen = ", ".join(str(p) for p in shared_found + static_found) or "none"
    raise NodeNotFound(
        "Could not find libnode (shared libnode.so/libnode.dylib or static libnode.a) together with "
        f"matching Node.js headers. Libraries seen: {seen}.\n"
        "Options: install your distro's libnode-dev (Debian/Ubuntu) / nodejs-devel, build Node.js with\n"
        "`./configure --shared && make -j$(nproc)` (or `--enable-static`, with CFLAGS=-fPIC) and set\n"
        "NODE_SOURCE_DIR, or set NODE_LIBRARY and NODE_INCLUDE_DIR explicitly.")


def runtime_name(lib) -> str:
    """File name the dynamic loader looks for when loading `lib`.

    Windows: the DLL name. Linux: the ELF SONAME (libnode.so.137, not the
    libnode.so development symlink). macOS: the last component of the Mach-O
    install name (libnode.137.dylib). Used when bundling libnode next to the
    extension (NODEBRIDGE_BUNDLE_RUNTIME=1).
    """
    p = Path(lib)
    if IS_WIN:
        return p.name
    try:
        if IS_MAC and shutil.which("otool"):
            out = subprocess.check_output(["otool", "-D", str(p)], text=True,
                                          stderr=subprocess.DEVNULL).splitlines()
            if len(out) >= 2 and out[1].strip():
                return Path(out[1].strip()).name
        elif not IS_MAC:
            for cmd in (["readelf", "-d"], ["objdump", "-p"]):
                if shutil.which(cmd[0]):
                    out = subprocess.check_output(cmd + [str(p)], text=True,
                                                  stderr=subprocess.DEVNULL)
                    m = re.search(r"SONAME\)?\s+(?:Library soname: \[)?([^\s\]]+)", out)
                    if m:
                        return m.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    # Fallback: follow the symlink chain to the versioned name.
    pat = re.compile(r"^libnode\.\d+\.dylib$" if IS_MAC else r"^libnode\.so\.\d+$")
    q = p
    for _ in range(16):
        if pat.match(q.name):
            return q.name
        if not q.is_symlink():
            break
        q = q.parent / os.readlink(q)
    m = re.match(r"^(libnode\.so\.\d+)", p.resolve().name)
    return m.group(1) if m else p.name


def find_node() -> NodeConfig:
    return find_windows() if IS_WIN else find_unix()


# Backwards compatible name used by the old compile.py
def get_node_headers():
    cfg = find_node()
    return {
        "os_name": sys.platform,
        "node_version": cfg.node_version,
        "headers": {
            "include": cfg.include_dirs,
            "libnode": cfg.library,
            "static_build": cfg.kind == "static",
        },
    }


if __name__ == "__main__":
    try:
        print(json.dumps(find_node().to_dict(), indent=2))
    except NodeNotFound as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
