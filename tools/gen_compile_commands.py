#!/usr/bin/env python3
"""Generate compile_commands.json (+ keep .clangd in sync) so clangd / clang-tidy / VS Code's
clangd extension understand *all* C/C++ sources of this repository.

    python tools/gen_compile_commands.py [--python PYTHON] [--node-source DIR]
                                         [--node-include DIR]... [--addon-api DIR]
                                         [--compiler clang-cl|clang++] [--abi auto|abi3|abi3-310|abi3-312|abi3t]
                                         [-o compile_commands.json]

There are two kinds of translation units, built differently, so each gets its own flags.
The flags are not hand-copied: they come from the same code that does the real builds.

  nodebridge side (Python extension embedding Node):  src/nodebridge.cc, src/nodewrapper.cc,
      include/nodewrapper.h        <- setup.py: find_node.py (Node/V8/libuv include dirs and
      V8 defines), the Python include dir (full CPython API, no Py_LIMITED_API), BUILDING_NODE_EXTENSION, generated
      build/gen/nodebridge_js.h (created here via tools/embed_js.py when missing).
  pybridge side (Node addon embedding Python):         src/pybridge.cc, src/pywrapper.cc,
      include/pywrapper.h          <- binding.gyp: Python include dir (get_python_config.py),
      node-addon-api, Node headers (node-gyp cache, else the Node found by find_node.py),
      Py_LIMITED_API, NAPI_DISABLE_CPP_EXCEPTIONS.

Windows: entries use the `clang-cl` driver with MSVC-style flags (/I /D /std:c++20 /EHsc ...), so
clangd mimics MSVC (target x86_64-pc-windows-msvc, MSVC STL + Windows SDK discovered from the
installed Visual Studio, or from %INCLUDE% when set). Elsewhere: `clang++ -std=c++20 -fPIC`.
The compiler need not exist on disk; clangd only uses the command to pick the driver mode.

Environment (same as setup.py): NODE_SOURCE_DIR, NODE_LIBRARY, NODE_INCLUDE_DIR, ...;
plus NODE_ADDON_API_DIR / NODE_GYP_DEVDIR for the pybridge side.
--abi (or PYBRIDGE_ABI / NODEBRIDGE_ABI): Limited-API flavour of the *pybridge* addon only.
nodebridge itself always uses the full CPython API. The pybridge side is 3.10 abi3, or abi3t on
a free-threaded Python):
  abi3-310 -> Py_LIMITED_API=0x030A0000 (PyObject_HEAD layout, PyInit_ path)
  abi3-312 -> Py_LIMITED_API=0x030C0000 (PEP 697 layout: PyObject_GetTypeData)
  abi3t    -> Py_LIMITED_API = Py_TARGET_ABI3T = 0x030F0000 (PEP 803, needs 3.15+ headers;
              shows the PyModExport_ code path)
  abi3 / auto (default) = like setup.py: abi3t on a free-threaded Python, else abi3-312 on
  Python >= 3.12 and abi3-310 below.
Run it again after changing Python/Node versions. Use `python tools/gen_compile_commands.py --help`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import sysconfig
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # find_node, get_python_config
sys.path.insert(0, str(ROOT / "tools"))

IS_WIN = sys.platform == "win32"
STD = "c++20"
GEN_DIR = ROOT / "build" / "gen"

NODEBRIDGE_FILES = ["src/nodebridge.cc", "src/nodewrapper.cc", "include/nodewrapper.h"]
PYBRIDGE_FILES = ["src/pybridge.cc", "src/pywrapper.cc", "include/pywrapper.h"]


def limited_api_defines(abi: str) -> list[tuple[str, str | None]]:
    # single source of truth: setup.py's table (versions) / get_python_config.py (pybridge)
    from get_python_config import ABI3T_VERSION, LIMITED_API_VERSION
    abi = abi.replace("_", "-")
    if abi in ("auto", "abi3"):
        if sysconfig.get_config_var("Py_GIL_DISABLED"):
            abi = "abi3t"
        else:
            abi = "abi3-312" if sys.version_info >= (3, 12) else "abi3-310"
    if abi == "abi3t":
        return [("Py_LIMITED_API", ABI3T_VERSION), ("Py_TARGET_ABI3T", ABI3T_VERSION)]
    if abi == "abi3-312":
        return [("Py_LIMITED_API", "0x030C0000")]
    return [("Py_LIMITED_API", LIMITED_API_VERSION)]   # abi3-310


def posix(p) -> str:
    return str(p).replace("\\", "/")


def python_include(args) -> str:
    inc = args.python_include or sysconfig.get_paths()["include"]
    if not (Path(inc) / "Python.h").exists():
        sys.exit(f"error: Python.h not found in {inc} (use --python-include DIR, or run this "
                 "script with the interpreter you build against)")
    return inc


def node_gyp_cache_dirs() -> list[Path]:
    env = os.environ.get("NODE_GYP_DEVDIR") or os.environ.get("npm_config_devdir")
    if env:
        return [Path(env)]
    if IS_WIN:
        return [Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "node-gyp" / "Cache"]
    if sys.platform == "darwin":
        return [Path.home() / "Library/Caches/node-gyp"]
    return [Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "node-gyp"]


def node_gyp_headers(version: str | None) -> str | None:
    """Headers node-gyp itself would compile pybridge against: <cache>/<ver>/include/node."""
    found = []
    for cache in node_gyp_cache_dirs():
        if cache.is_dir():
            for d in cache.iterdir():
                inc = d / "include" / "node"
                if (inc / "node_api.h").exists():
                    found.append((d.name, inc))
    if not found:
        return None
    if version:
        for name, inc in found:
            if name == version:
                return str(inc)
        major = version.split(".")[0]
        found = [f for f in found if f[0].split(".")[0] == major] or found

    def key(item):
        return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", item[0]))
    return str(max(found, key=key)[1])


def find_addon_api(args) -> str | None:
    cands = [args.addon_api, os.environ.get("NODE_ADDON_API_DIR")]
    p = ROOT
    while True:  # node resolution: ./node_modules, ../node_modules, ...
        cands.append(str(p / "node_modules" / "node-addon-api"))
        if p.parent == p:
            break
        p = p.parent
    for c in cands:
        if c and (Path(c) / "napi.h").exists():
            return str(Path(c))
    return None


def try_find_node(args):
    if args.node_source:
        os.environ["NODE_SOURCE_DIR"] = args.node_source
    if args.node_include:
        os.environ.setdefault("NODE_INCLUDE_DIR", os.pathsep.join(args.node_include))
    try:
        from find_node import find_node
        return find_node()
    except Exception as e:  # NodeNotFound or anything else: report, keep going
        print(f"warning: Node.js not found ({str(e).splitlines()[0]}); nodebridge-side entries "
              "will lack Node/V8 headers. Set NODE_SOURCE_DIR (or pass --node-source).",
              file=sys.stderr)
        return None


def flags(compiler: str, includes: list[str], defines: list[tuple[str, str | None]]) -> list[str]:
    msvc = "clang-cl" in compiler
    out = [compiler]
    if msvc:
        out += [f"/std:{STD}", "/Zc:__cplusplus", "/EHsc", "/utf-8", "/permissive-",
                "/Zc:inline"]
        out += [f"/I{posix(i)}" for i in includes]
        out += [f"/D{k}" if v is None else f"/D{k}={v}" for k, v in defines]
        # MSVC-specific warning knobs; clang-cl ignores unknown /wd numbers silently.
        out += ["/wd4251", "/wd4244", "/wd4267", "-Wno-unused-parameter",
                "-Wno-deprecated-declarations"]
    else:
        out += [f"-std={STD}", "-fPIC", "-Wno-unused-parameter", "-Wno-deprecated-declarations"]
        out += [f"-I{posix(i)}" for i in includes]
        out += [f"-D{k}" if v is None else f"-D{k}={v}" for k, v in defines]
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--python-include", help="Python include dir (default: this interpreter's)")
    ap.add_argument("--node-source", help="Node.js source/build tree (default: NODE_SOURCE_DIR / auto)")
    ap.add_argument("--node-include", action="append", help="extra Node/V8/libuv include dir")
    ap.add_argument("--addon-api", help="node-addon-api dir (contains napi.h)")
    ap.add_argument("--compiler", help="driver name in the database (default: clang-cl on "
                                       "Windows, clang++ elsewhere)")
    ap.add_argument("--abi", choices=("auto", "abi3", "abi3-310", "abi3-312", "abi3t"),
                    default=(os.environ.get("PYBRIDGE_ABI") or os.environ.get("NODEBRIDGE_ABI") or "auto").lower()
                    if (os.environ.get("PYBRIDGE_ABI") or os.environ.get("NODEBRIDGE_ABI") or "auto").lower() in
                    ("auto", "abi3", "abi3-310", "abi3-312", "abi3t") else "auto",
                    help="Limited-API flavour for pybridge only (default: PYBRIDGE_ABI / NODEBRIDGE_ABI / auto)")
    ap.add_argument("-o", "--output", default=str(ROOT / "compile_commands.json"))
    args = ap.parse_args()

    compiler = args.compiler or ("clang-cl" if IS_WIN else "clang++")
    py_inc = python_include(args)
    # nodebridge: full CPython API (no Py_LIMITED_API).
    # pybridge: still Limited API (3.10 abi3, or abi3t on a free-threaded 3.15t).
    pb_limited = limited_api_defines(args.abi)
    node = try_find_node(args)

    # ---- nodebridge side (setup.py) ---------------------------------------------------------
    if not (GEN_DIR / "nodebridge_js.h").exists():
        try:
            import embed_js
            embed_js.generate(GEN_DIR / "nodebridge_js.h")
        except Exception as e:
            print(f"warning: could not generate nodebridge_js.h: {e}", file=sys.stderr)
    nb_inc = [str(ROOT / "include"), str(GEN_DIR), py_inc]
    nb_def = [("BUILDING_NODE_EXTENSION", "1"), ("NODE_GYP_MODULE_NAME", "nodebridge")]
    if node:
        nb_inc += [d for d in node.include_dirs if d not in ("/usr/include", "/usr/local/include")]
        nb_def += list(node.defines)
    if IS_WIN:
        nb_def += [("USING_V8_SHARED", "1"), ("USING_UV_SHARED", "1"), ("NOMINMAX", None),
                   ("WIN32_LEAN_AND_MEAN", None), ("_HAS_EXCEPTIONS", "1")]

    # ---- pybridge side (binding.gyp) --------------------------------------------------------
    addon = find_addon_api(args)
    node_gyp_inc = node_gyp_headers(getattr(node, "node_version", None))
    pb_inc = [py_inc, str(ROOT / "include")]
    if addon:
        pb_inc.append(addon)
    else:
        print("warning: node-addon-api not found (run `npm install`, or set NODE_ADDON_API_DIR); "
              "pybridge.cc / pywrapper.cc will report 'napi.h not found'", file=sys.stderr)
    if node_gyp_inc:
        pb_inc.append(node_gyp_inc)
    elif node:
        pb_inc += node.include_dirs
    else:
        print("warning: no Node headers for the pybridge side (node-gyp cache empty, Node not found)",
              file=sys.stderr)
    pb_def = [("NAPI_DISABLE_CPP_EXCEPTIONS", None), ("BUILDING_NODE_EXTENSION", "1"),
              ("NODE_GYP_MODULE_NAME", "pybridge"), *pb_limited]
    if IS_WIN:
        pb_def += [("NOMINMAX", None), ("WIN32_LEAN_AND_MEAN", None), ("_HAS_EXCEPTIONS", "1")]

    entries = []
    for files, inc, dfn in ((NODEBRIDGE_FILES, nb_inc, nb_def), (PYBRIDGE_FILES, pb_inc, pb_def)):
        for rel in files:
            f = ROOT / rel
            if not f.exists():
                continue
            cmd = flags(compiler, inc, dfn)
            if f.suffix == ".h":
                cmd += ["/TP"] if "clang-cl" in compiler else ["-x", "c++-header"]
            cmd.append(posix(f))
            entries.append({"directory": posix(ROOT), "file": posix(f), "arguments": cmd})

    Path(args.output).write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {args.output} ({len(entries)} entries)")
    defs_text = ", ".join("%s=%s" % kv for kv in pb_limited)
    print(f"  Python headers : {py_inc}   ({defs_text})")
    print(f"  Node (nodebridge): {getattr(node, 'source', 'NOT FOUND')}")
    print(f"  Node (pybridge)  : {node_gyp_inc or (node and 'same as nodebridge') or 'NOT FOUND'}")
    print(f"  node-addon-api   : {addon or 'NOT FOUND'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
