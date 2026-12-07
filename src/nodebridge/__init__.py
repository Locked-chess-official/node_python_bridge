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
    for d in getattr(_rt, "LIBNODE_DIRS", ()) if _rt is not None else ():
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
        f"{err}\nnodebridge could not load {name}"
        + (f" (built against Node.js {built}, NODE_MODULE_VERSION {abi}; the library must have the same ABI)"
           if abi else "")
        + f".\nSearched: {searched}\n{fix}")


if _IS_WIN:
    # The .pyd imports libnode.dll; Python only searches the module's own
    # directory and directories registered with os.add_dll_directory().
    for _d in _candidate_dirs():
        if (_d / "libnode.dll").exists():
            if _d != _here:
                _dll_dirs.append(os.add_dll_directory(str(_d)))
            break

try:
    from .nodebridge import (  # noqa: E402
        NODE_VERSION,
        JSError,
        NodeInterpreter,
        NodeObject,
        node_version,
        run_js,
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
                run_js,
            )
        except ImportError as _e2:
            raise _help(_e2) from _e2
    else:
        raise _help(_e) from _e

__all__ = ["NodeInterpreter", "NodeObject", "JSError", "run_js", "node_version", "NODE_VERSION"]
