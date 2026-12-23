"""nodebridge -- run Node.js inside Python.

    from nodebridge import NodeInterpreter
    js = NodeInterpreter()
    js.run("var counter = 1")
    js.run("counter += 1")                      # same namespace -> 2
    js.run("import os from 'node:os'; os.platform()")

    python -m nodebridge script.js args...      # run a node script
    python -m nodebridge npm install ...        # run npm

The extension links against libnode (libnode.dll / libnode.so.<ABI> / libnode.<ABI>.dylib).

* Windows: libnode.dll is looked up next to this file (bundled wheels, or a file link
  made by an in-place build), then in the directory recorded at build time in
  _node_runtime.py, then in NODE_DLL_PATH / NODE_LIBRARY / NODE_SOURCE_DIR.
* Linux/macOS: libnode is never bundled. It is loaded from the system by the dynamic
  loader (rpath, LD_LIBRARY_PATH / DYLD_LIBRARY_PATH, ldconfig). If that fails, the
  directories below are tried and preloaded explicitly: NODE_DLL_PATH / NODE_LIBRARY
  (file or directory), NODE_SOURCE_DIR/out/Release, the build-time location and
  common prefixes (Homebrew, /usr/local).
"""
import os
import sys
from pathlib import Path

try:
    from . import _node_runtime as _rt
except ImportError:  # built by an older setup.py / plain source checkout
    _rt = None

_here = Path(__file__).resolve().parent
_dll_dirs = []
_IS_WIN = sys.platform == "win32"
_IS_MAC = sys.platform == "darwin"


def _env_dirs():
    for var in ("NODE_DLL_PATH", "NODE_LIBRARY"):
        if os.environ.get(var):
            p = Path(os.environ[var])
            yield p.parent if p.is_file() else p
    for var in ("NODE_SOURCE_DIR", "NODE_DIR"):
        if os.environ.get(var):
            for build in ("Release", "Debug"):
                yield Path(os.environ[var]) / "out" / build
                yield Path(os.environ[var]) / "out" / build / "lib"


def _recorded_dirs():
    # Bundled wheels have libnode next to this file; never look at build-machine paths.
    if _rt is None or getattr(_rt, "BUNDLED", False):
        return
    for d in getattr(_rt, "LIBNODE_DIRS", ()) or ():
        if Path(d).is_dir():
            yield Path(d)


def _system_dirs():
    if _IS_MAC:
        for d in ("/opt/homebrew/lib", "/opt/homebrew/opt/node/lib", "/usr/local/opt/node/lib",
                  "/usr/local/lib"):
            yield Path(d)
    else:
        for d in ("/usr/local/lib", "/usr/lib", "/usr/lib64", "/usr/lib/x86_64-linux-gnu",
                  "/usr/lib/aarch64-linux-gnu"):
            yield Path(d)


def _candidate_dirs():
    if _IS_WIN:
        yield _here
        yield from _recorded_dirs()
        yield from _env_dirs()
    else:
        yield from _env_dirs()
        yield from _recorded_dirs()
        yield from _system_dirs()


def _libnode_patterns():
    name = getattr(_rt, "LIBNODE_NAME", None) if _rt is not None else None
    if name:
        return [name]
    return ["libnode*.dylib"] if _IS_MAC else ["libnode.so.*", "libnode.so"]


def _preload_libnode():
    """Non-Windows fallback: load libnode from a known directory before the extension."""
    import ctypes
    for d in _candidate_dirs():
        if not d.is_dir():
            continue
        for pat in _libnode_patterns():
            hits = sorted(d.glob(pat))
            if hits:
                try:
                    ctypes.CDLL(str(hits[0]), mode=getattr(ctypes, "RTLD_GLOBAL", 0))
                    return str(hits[0])
                except OSError:
                    continue
    return None


def _help(err):
    name = getattr(_rt, "LIBNODE_NAME", None) or ("libnode.dll" if _IS_WIN else "libnode")
    abi = getattr(_rt, "NODE_MODULE_VERSION", None)
    built = getattr(_rt, "NODE_VERSION", None)
    searched = ", ".join(str(d) for d in _candidate_dirs()) or "-"
    if _IS_WIN:
        fix = ("Windows wheels built with NODEBRIDGE_BUNDLE_RUNTIME=1 contain libnode.dll; otherwise point "
               "NODE_DLL_PATH at the directory (or file) of libnode.dll, or NODE_SOURCE_DIR at a Node.js source "
               "tree built with `vcbuild.bat release x64 dll`.")
    else:
        pkg = ("brew install node" if _IS_MAC else
               "install your distro's libnode-dev (Debian/Ubuntu) / nodejs-devel, or build Node.js with "
               "`./configure --shared`")
        var = "DYLD_LIBRARY_PATH" if _IS_MAC else "LD_LIBRARY_PATH"
        fix = (f"nodebridge does not bundle libnode on this platform; it needs a shared libnode "
               f"({pkg}). If it is installed in a non-standard place, set NODE_DLL_PATH to its directory "
               f"(or file), NODE_SOURCE_DIR to a Node.js source tree, or {var}.")
    return ImportError(
        f"{err}\nnodebridge could not load {name}" + (" (imported through node.dll, its forwarder)" if _IS_WIN and getattr(_rt, "LINKS_NODE_DLL", False) else "")
        + (f" (built against Node.js {built}, NODE_MODULE_VERSION {abi}; the library must have the same ABI)"
           if abi else "")
        + f".\nSearched: {searched}\n{fix}")


if _IS_WIN:
    # The .pyd imports node.dll (a forwarder to libnode.dll; libnode.dll directly when the build had
    # no node.dll); Python only searches the module's own directory and directories registered with
    # os.add_dll_directory(). node.dll and libnode.dll both live in the package directory (bundled
    # wheels, in-place dev builds) or beside each other in the linked Node.js tree's out/Release.
    _added = set()
    for _d in _candidate_dirs():
        if (_d / "libnode.dll").exists():
            if _d != _here:
                _dll_dirs.append(os.add_dll_directory(str(_d)))
                _added.add(os.path.normcase(str(_d)))
            break
    # link/dev mode: the recorded node.dll of the linked tree (normally the same directory as libnode.dll)
    _rec_nd = None if _rt is None or getattr(_rt, "BUNDLED", False) else getattr(_rt, "NODE_DLL", None)
    if _rec_nd and Path(_rec_nd).is_file():
        _nd_dir = Path(_rec_nd).parent
        if _nd_dir != _here and os.path.normcase(str(_nd_dir)) not in _added:
            try:
                _dll_dirs.append(os.add_dll_directory(str(_nd_dir)))
            except OSError:
                pass

try:
    from .nodebridge import (  # noqa: E402
        NODE_VERSION,
        JSError,
        NodeInterpreter,
        NodeObject,
        node_version,
        shutdown,
    )
except ImportError as _e:
    if "libnode" not in str(_e) and not (_IS_WIN and "DLL" in str(_e)):
        raise
    if not _IS_WIN and _preload_libnode():
        # the library was found in a known directory: retry once
        try:
            from .nodebridge import (  # noqa: E402,F811
                NODE_VERSION,
                JSError,
                NodeInterpreter,
                NodeObject,
                node_version,
                shutdown,
            )
        except ImportError as _e2:
            raise _help(_e2) from _e2
    else:
        raise _help(_e) from _e


# ---------------------------------------------------------------------------
# node.dll (Windows): export-forwarder to libnode.dll (generated by tools/node_dll.py at build time)
#
# Addons built with cmake-js (zeromq, ...) delay-load their N-API symbols from a module named
# "node.dll" (GetModuleHandle("node.dll"), then the host exe -- python.exe exports nothing -> crash).
# nodebridge.pyd is linked against node.dll (import library generated at build time, setup.py), so the
# loader loads node.dll -- and through its forwarders libnode.dll -- together with the extension;
# _node_runtime.LINKS_NODE_DLL records that. Only an extension that still imports libnode.dll
# directly (no node.dll could be generated) falls back to preloading a node.dll before any user JS
# runs. Standalone node.exe does not need it.
#   bundled wheel: nodebridge/node.dll
#   link/dev mode: <tree>/out/Release/node.dll of the tree node.exe / headers come from
#                  (NODEBRIDGE_NODE_EXE, NODE_SOURCE_DIR / NODE_DIR, recorded NODE_DLL), else next to this file
# A missing or unloadable node.dll is never an error.
# ---------------------------------------------------------------------------
_node_dll_handle = None          # keeps the module loaded for the life of the process
_node_dll_path = None            # the file that was loaded, if any


def _node_dll_debug(msg):
    if os.environ.get("NODEBRIDGE_DEBUG"):
        print(f"[nodebridge] node.dll: {msg}", file=sys.stderr)


def _node_dll_candidates():
    here = _here / "node.dll"
    if _rt is None or getattr(_rt, "BUNDLED", False):
        yield here                    # a bundled wheel never looks outside the package
        return
    exe = os.environ.get("NODEBRIDGE_NODE_EXE")
    if exe:
        yield Path(exe).expanduser().parent / "node.dll"
    for var in ("NODE_SOURCE_DIR", "NODE_DIR"):
        if os.environ.get(var):
            for build in ("Release", "Debug"):
                yield Path(os.environ[var]).expanduser() / "out" / build / "node.dll"
    rec = getattr(_rt, "NODE_DLL", None)
    if rec:
        yield Path(rec)
    yield here


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetModuleHandleW.restype = ctypes.c_void_p
    k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    k.LoadLibraryExW.restype = ctypes.c_void_p
    k.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD]
    return k


def _preload_node_dll(kernel32=None, candidates=None):
    """Load the forwarder node.dll into the process (Windows). Returns the loaded path or None;
    never raises."""
    global _node_dll_handle, _node_dll_path
    if not _IS_WIN:
        return None
    try:
        if _node_dll_handle:
            return _node_dll_path
        k = kernel32 or _kernel32()
        if k.GetModuleHandleW("node.dll"):
            _node_dll_debug("a module named node.dll is already loaded; not loading another")
            return None
        for cand in (candidates if candidates is not None else _node_dll_candidates()):
            cand = Path(cand)
            if not cand.is_file():
                continue
            full = str(cand.resolve())
            h = k.LoadLibraryExW(full, None, 0x00000008)       # LOAD_WITH_ALTERED_SEARCH_PATH
            if h:
                _node_dll_handle, _node_dll_path = h, full
                _node_dll_debug(f"loaded {full}")
                return full
            _node_dll_debug(f"LoadLibraryExW({full}) failed")
        _node_dll_debug("no node.dll found (cmake-js addons such as zeromq will not load in-process)")
    except Exception as e:                  # noqa: BLE001 - optional helper, never fatal
        _node_dll_debug(f"preload failed: {e!r}")
    return None


def _needs_node_dll_preload():
    return _IS_WIN and not getattr(_rt, "LINKS_NODE_DLL", False)


if _needs_node_dll_preload():
    # Only for builds whose extension still imports libnode.dll directly (no node.dll could be
    # generated at build time, or an older build): otherwise the loader already brought node.dll in.
    _preload_node_dll()


def _is_node_sdk(d: Path) -> bool:
    """True if d has the node-gyp --nodedir layout (<d>/include/node/node.h)."""
    return (d / "include" / "node" / "node.h").is_file()


def _explicit_node_dir() -> Path | None:
    """$NODEBRIDGE_NODE_DIR: the explicit override above every other source."""
    v = os.environ.get("NODEBRIDGE_NODE_DIR")
    if v:
        p = Path(v).expanduser()
        if _is_node_sdk(p):
            return p.resolve()
        if (p / "src" / "node.h").is_file():      # a Node.js source tree: use its generated SDK
            return tree_sdk_dir(p)
    return None


def _bundled_node_dir() -> Path | None:
    """nodebridge/node/ shipped inside the wheel, if present."""
    sdk = _here / "node"
    return sdk if _is_node_sdk(sdk) else None


def _same_path(a, b) -> bool:
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, ValueError):
        return False


def _built_tree_sdk(tree: Path) -> Path | None:
    """nodebridge/node/ when setup.py generated it from this very source tree (SDK_SOURCE == 'tree',
    same headers via tools/install.py, Release/node.lib = copy of the tree's libnode.lib) and it still
    matches the tree; None otherwise (then the cache SDK of tree_sdk_dir() is used)."""
    rt = _rt
    if rt is None or getattr(rt, "SDK_SOURCE", None) != "tree":
        return None
    if not getattr(rt, "SDK_TREE", None) or not _same_path(rt.SDK_TREE, tree):
        return None
    sdk = _bundled_node_dir()
    if sdk is None:
        return None
    try:
        from . import sdk as _sdkmod
        return None if _sdkmod.stale_problems(sdk) else sdk
    except Exception:  # noqa: BLE001 -- never let a check break node_dir()
        return None


# ---------------------------------------------------------------------------
# SDK for a custom Node.js source tree
#
# node-gyp --nodedir <d> looks for headers in <d>/include/node and <d>/src (+ deps/v8/include,
# deps/uv/include, ...), and on Windows links <d>/$(Configuration)/node.lib. A source tree has its
# headers (src/, deps/) and <tree>/out/Release/libnode.lib, but no <tree>/Release/node.lib, and
# <tree>/out/Release/node.lib is the import library of node.exe, not of libnode.dll. So a small
# SDK in the node-gyp layout is generated in a cache directory:
#     <cache>/include/node/**   hard link (else copy) of the tree's public headers
#     <cache>/Release/node.lib  hard link (else copy) of <tree>/out/Release/libnode.lib (Windows)
#     <cache>/Debug/node.lib    same for a Debug build, if present
# The tree itself is never modified.
# ---------------------------------------------------------------------------
_SDK_SRC_HEADERS = (
    "node.h", "node_api.h", "js_native_api.h", "js_native_api_types.h", "node_api_types.h",
    "node_buffer.h", "node_object_wrap.h", "node_version.h",
)


def _sdk_cache_root() -> Path:
    v = os.environ.get("NODEBRIDGE_SDK_CACHE")
    if v:
        return Path(v).expanduser()
    if _IS_WIN:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "nodebridge" / "node-sdk"


def _tree_sdk_files(tree: Path) -> list[tuple[Path, str]]:
    """(source file, path inside the SDK) in the node-gyp nodedir layout."""
    out: list[tuple[Path, str]] = []
    inc = "include/node/"
    for name in ("config.gypi", "common.gypi"):
        if (tree / name).is_file():
            out.append((tree / name, inc + name))
    for name in _SDK_SRC_HEADERS:
        if (tree / "src" / name).is_file():
            out.append((tree / "src" / name, inc + name))
    for sub in ("deps/v8/include", "deps/uv/include"):
        base = tree / sub
        if base.is_dir():
            for f in sorted(base.rglob("*.h")):
                if f.is_file():
                    out.append((f, inc + f.relative_to(base).as_posix()))
    for name in ("zconf.h", "zlib.h"):
        if (tree / "deps" / "zlib" / name).is_file():
            out.append((tree / "deps" / "zlib" / name, inc + name))
    if _IS_WIN:
        for build in ("Release", "Debug"):
            lib = tree / "out" / build / "libnode.lib"
            if lib.is_file():
                out.append((lib, f"{build}/node.lib"))
    return out


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
        return
    except OSError:
        pass
    import shutil
    shutil.copy2(src, dst)


def tree_sdk_dir(tree: str | Path) -> Path | None:
    """node-gyp nodedir for a Node.js source tree (generated in the cache), or None."""
    import hashlib
    import shutil
    tree = Path(tree).resolve()
    if not (tree / "src" / "node.h").is_file():
        return None
    files = _tree_sdk_files(tree)
    if not files:
        return None
    key = hashlib.sha1(os.path.normcase(str(tree)).encode("utf-8")).hexdigest()[:10]
    root = _sdk_cache_root()
    sdk = root / f"{tree.name}-{key}"
    stamp = "\n".join([str(tree)] + [
        f"{rel}|{src.stat().st_size}|{src.stat().st_mtime_ns}" for src, rel in files])
    if _IS_WIN:
        from . import _delay_load
        stamp += "\ndelay-load=" + _delay_load.overlay_fingerprint()
    stamp_file = root / f"{tree.name}-{key}.stamp"     # outside the SDK: not seen by node-gyp
    try:
        if sdk.is_dir() and stamp_file.is_file() and \
                stamp_file.read_text(encoding="utf-8") == stamp:
            return sdk
        root.mkdir(parents=True, exist_ok=True)
        tmp = root / f".{tree.name}-{key}.{os.getpid()}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        for src, rel in files:
            _link_or_copy(src, tmp / rel)
        if _IS_WIN:
            # common.gypi -> wrapper + nodebridge delay-load hook (never written through the
            # hard link to the tree's common.gypi: the overlay replaces the directory entry)
            from . import _delay_load
            _delay_load.apply_overlay(tmp)
        if sdk.exists():
            shutil.rmtree(sdk, ignore_errors=True)
        try:
            os.replace(tmp, sdk)
        except OSError:
            if not sdk.is_dir():
                raise
            shutil.rmtree(tmp, ignore_errors=True)   # another process finished first
        stamp_file.write_text(stamp, encoding="utf-8")
    except OSError:
        return None
    return sdk if _is_node_sdk(sdk) else None


def node_dir() -> str | None:
    """Directory of the Node.js headers / import library used by node-gyp (--nodedir).

    Layout (node-gyp nodedir):
      <node_dir>/include/node/      Node headers
      <node_dir>/Release/node.lib   import library of libnode.dll (Windows)
    nodebridge/node/ in Windows wheels additionally has node_modules/npm/ (npm / npx CLI).

    Resolution order (the headers always match the node.exe of node_exe()):
      1. $NODEBRIDGE_NODE_DIR (explicit override): an SDK directory with include/node/node.h, or a
         Node.js source tree (src/node.h), which is turned into a generated SDK like 2.
      2. the custom Node.js source tree that node_exe() comes from ($NODE_SOURCE_DIR /
         $NODE_DIR, the tree of $NODEBRIDGE_NODE_EXE, or the custom tree linked at build time):
         the SDK in this package when setup.py generated it from that tree and it is not stale
         (nodebridge/node/, same layout as the wheel SDK), else a generated SDK for that tree in
         the cache (%LOCALAPPDATA% / $XDG_CACHE_HOME, override $NODEBRIDGE_SDK_CACHE)
      3. the SDK bundled in this package (nodebridge/node/)
    Linux/macOS builds against the system libnode never use 2. A node on PATH is never used.
    None if there is no SDK.
    """
    d = _explicit_node_dir()
    if d is None:
        from .__main__ import node_exe_source
        _, tree = node_exe_source()
        if tree is not None:
            d = _built_tree_sdk(tree) or tree_sdk_dir(tree)
    if d is None:
        d = _bundled_node_dir()
    if d is not None and _IS_WIN:
        d = _ensure_delay_load_overlay(Path(d))
    return str(d) if d else None


def _ensure_delay_load_overlay(sdk: Path) -> Path:
    """Windows: the SDK node-gyp builds against carries the delay-load overlay (also when it was
    generated by an older nodebridge, e.g. a wheel SDK installed before this feature). Returns the
    SDK, or an overlaid copy in the SDK cache when the SDK itself cannot be written."""
    try:
        from . import _delay_load
        if _delay_load.overlay_current(sdk):
            return sdk
        return Path(_delay_load.runtime_overlay_sdk(sdk, _sdk_cache_root()))
    except Exception:  # noqa: BLE001 -- never let the overlay break node_dir()
        return sdk


def include_dir() -> str | None:
    """Node headers directory (<node_dir>/include/node) of node_dir(), or None."""
    d = node_dir()
    return str(Path(d) / "include" / "node") if d else None


def npm_path() -> str | None:
    """Path of the npm CLI (npm-cli.js) used by `python -m nodebridge npm`, or None.

    Same resolution order as `python -m nodebridge npm` (see nodebridge.__main__.find_npm_cli):
    $NODEBRIDGE_NPM_CLI, $NODEBRIDGE_NODE_DIR/node_modules/npm, the bundled
    nodebridge/node/node_modules/npm, then (only if nothing is bundled) the npm recorded at
    build time, $NODE_SOURCE_DIR / $NODE_DIR and an npm / node on PATH.
    """
    from .__main__ import find_npm_cli
    p = find_npm_cli("npm")
    return str(p) if p else None


def node_exe() -> str | None:
    """Path of the real ``node`` executable npm lifecycle scripts / node-gyp run, or None.

    Windows: $NODEBRIDGE_NODE_EXE, then the configured local Node.js tree ($NODE_SOURCE_DIR /
    $NODE_DIR -> out/Release/node.exe), then the source tree linked at build time, then the
    node.exe bundled in the wheel (nodebridge/node.exe, next to libnode.dll). Each candidate
    needs libnode.dll beside it.
    Linux/macOS: only for builds against a custom Node.js source tree (same order, ``node``);
    None for builds against the system / Homebrew / distro libnode. PATH is never searched.
    node_dir() / include_dir() use the headers of the tree this executable comes from
    ($NODEBRIDGE_NODE_EXE pairs with the tree that contains it, <tree>/out/<config>/node.exe).
    """
    from .__main__ import find_node_exe
    p = find_node_exe()
    return str(p) if p else None


__all__ = ["NodeInterpreter", "NodeObject", "JSError", "shutdown", "node_version", "NODE_VERSION",
           "node_dir", "include_dir", "npm_path", "node_exe"]
