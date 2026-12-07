"""Python build settings for the Node -> Python addon (binding.gyp).

The addon embeds Python through the Limited API (Py_LIMITED_API, PEP 384), so
one pybridge.node works with every CPython >= the minimum below:

    python get_python_config.py include   -> Python include directory
    python get_python_config.py lib       -> library to link (python3.lib / python3t.lib
                                                 on Windows, -L<libdir> -lpython3.X[t]
                                                 elsewhere)
    python get_python_config.py rpath     -> -Wl,-rpath,<libdir> (POSIX; empty on Windows)
    python get_python_config.py limited   -> value for Py_LIMITED_API
    python get_python_config.py defines   -> preprocessor defines (one per line)
    python get_python_config.py abi       -> abi3 | abi3t

ABI (PYBRIDGE_ABI=auto|abi3|abi3t, default auto):
  * abi3  : Py_LIMITED_API=0x030A0000 -- any GIL-enabled CPython >= 3.10.
  * abi3t : Py_LIMITED_API=Py_TARGET_ABI3T=0x030F0000 (PEP 803) -- needed to embed a
            free-threaded CPython >= 3.15 (python3.15t); the same code also runs on a
            GIL-enabled 3.15+. auto picks abi3t for a free-threaded interpreter.
The library is always the one of the interpreter running this script (free-threaded
-> python3t.lib / libpython3.Xt), because an embedder must load the matching runtime.
"""
import os
import sys
import sysconfig
from pathlib import Path

# Keep in sync with include/pywrapper.h and python_requires in setup.py.
LIMITED_API_VERSION = "0x030A0000"   # 3.10 (abi3)
ABI3T_VERSION = "0x030F0000"         # 3.15 (abi3t, PEP 803)
MIN_VERSION = (3, 10)
major, minor = sys.version_info[:2]
FREE_THREADED = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))


def _abi():
    req = os.environ.get("PYBRIDGE_ABI", "auto").strip().lower() or "auto"
    if req not in ("auto", "abi3", "abi3t"):
        sys.exit(f"PYBRIDGE_ABI={req!r}: expected auto, abi3 or abi3t")
    if req == "auto":
        req = "abi3t" if FREE_THREADED else "abi3"
    if req == "abi3" and FREE_THREADED:
        sys.exit("PYBRIDGE_ABI=abi3: a free-threaded Python (python3.Xt) can only be "
                 "embedded through abi3t (CPython >= 3.15); use PYBRIDGE_ABI=abi3t/auto")
    if req == "abi3t" and sys.version_info < (3, 15):
        sys.exit(f"PYBRIDGE_ABI=abi3t needs CPython >= 3.15 (found {major}.{minor}"
                 f"{'t' if FREE_THREADED else ''}); free-threaded 3.13/3.14 have no "
                 "Limited API at all")
    return req


def _check():
    if sys.version_info[:2] < MIN_VERSION:
        sys.exit(f"Python >= {MIN_VERSION[0]}.{MIN_VERSION[1]} is required "
                 f"(found {major}.{minor})")
    _abi()


def get_limited():
    return ABI3T_VERSION if _abi() == "abi3t" else LIMITED_API_VERSION


def get_defines():
    d = [f"Py_LIMITED_API={get_limited()}"]
    if _abi() == "abi3t":
        d.append(f"Py_TARGET_ABI3T={ABI3T_VERSION}")
    return d


def get_python_include_dir():
    return sysconfig.get_paths()["include"]


def _posix_libpython():
    """(libdir, -l name) of the shared libpython to embed (POSIX)."""
    ver = sysconfig.get_config_var("LDVERSION") or f"{major}.{minor}{'t' if FREE_THREADED else ''}"
    dirs = [d for d in (sysconfig.get_config_var("LIBDIR"), sysconfig.get_config_var("LIBPL"),
                        str(Path(sys.base_prefix) / "lib")) if d]
    for d in dirs:
        for ext in (".so", ".dylib"):
            if (Path(d) / f"libpython{ver}{ext}").exists():
                return d, f"python{ver}"
    print(f"warning: no shared libpython{ver} found in {dirs}; this Python was probably "
          "built without --enable-shared and cannot be embedded easily", file=sys.stderr)
    return dirs[0] if dirs else "", f"python{ver}"


def get_python_lib():
    if sys.platform == "win32":
        # python3.lib -> python3.dll (python3t.lib -> python3t.dll for free-threaded):
        # the stable-ABI forwarder that loads python3XY[t].dll from the same
        # directory at run time.
        name = "python3t.lib" if FREE_THREADED else "python3.lib"
        for base in (sys.base_prefix, sys.prefix, sys.exec_prefix):
            lib = Path(base) / "libs" / name
            if lib.exists():
                return str(lib)
        libdir = sysconfig.get_config_var("LIBDIR") or str(Path(sys.base_prefix) / "libs")
        return str(Path(libdir) / name)
    # POSIX: there is no portable "stable" libpython to link an embedder
    # against, so link the running interpreter's libpython; the code itself is
    # still restricted to the Limited API.
    libdir, name = _posix_libpython()
    return f"-L{libdir} -l{name}"


def get_rpath():
    """Linker flag so libpython is found at run time (POSIX only)."""
    if sys.platform == "win32":
        return ""
    libdir, _ = _posix_libpython()
    return f"-Wl,-rpath,{libdir}" if libdir else ""


def main():
    _check()
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "include":
        print(get_python_include_dir())
    elif arg == "lib":
        print(get_python_lib())
    elif arg == "rpath":
        print(get_rpath())
    elif arg == "limited":
        print(get_limited())
    elif arg == "defines":
        print("\n".join(get_defines()))
    elif arg == "abi":
        print(_abi())
    else:
        print("Usage: get_python_config.py include|lib|rpath|limited|defines|abi",
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
