"""Build the `nodebridge` Python extension (Python -> Node.js).

    pip install .                           # build + install (see NODEBRIDGE_BUNDLE_RUNTIME below)
    pip wheel . -w dist                     # build a wheel
    python setup.py build_ext --inplace     # develop: module lands in src/nodebridge/

Node.js is located by find_node.py (see its docstring):
  * Windows: a source build of Node.js as a DLL (vcbuild.bat release x64 dll).
  * Linux/macOS: libnode.so / libnode.dylib (preferred) or libnode.a.

How libnode is shipped depends on the platform:
  * Windows: Node.js has no official DLL, so it is built from source (or fetched
    from a prebuilt archive, see below) and NODEBRIDGE_BUNDLE_RUNTIME decides:
      - unset / 0 (local development): libnode.dll is *not* copied.
        `build_ext --inplace` creates a file link src/nodebridge/libnode.dll ->
        <node>/out/Release/libnode.dll (symlink, falling back to a hard link when
        symlinks are not permitted); `pip install .` / `pip wheel .` put no DLL in
        the wheel. The directory of libnode.dll is recorded in
        nodebridge/_node_runtime.py and registered with os.add_dll_directory() at
        import time, so such a wheel only works on the machine it was built on.
      - 1 (set in CI / redistributable wheels): libnode.dll is copied into the
        package, the wheel is self-contained. (NODEBRIDGE_BUNDLE_LIBNODE=1 is an
        older alias.)
  * Linux/macOS: libnode is NEVER bundled (NODEBRIDGE_BUNDLE_RUNTIME is ignored).
    The extension links against the system's libnode (distro libnode-dev,
    Homebrew `node`, or a build pointed to by NODE_SOURCE_DIR / NODE_LIBRARY) and
    loads it at run time through the normal loader path; the library's name, the
    Node ABI and where it was found are recorded in _node_runtime.py to give a
    precise error when it is missing. A wheel built this way needs a libnode with
    the same SONAME (libnode.so.<NODE_MODULE_VERSION>) on the target machine.

Prebuilt Windows libnode: on Windows, if NODE_SOURCE_DIR / NODE_LIBRARY are unset
and no local shared tree is found, setup.py automatically downloads a trimmed
tree from Locked-chess-official/windows_node_build (default tag v26.14.0, overridable
via NODEBRIDGE_LIBNODE_TAG / _URL / _REPO / NODEBRIDGE_FETCH_LIBNODE=1) into
build/libnode-prebuilt/<tag>-<arch>/ and uses it as NODE_SOURCE_DIR.
NODEBRIDGE_FETCH_LIBNODE=0 disables the automatic fetch; an explicit NODE_SOURCE_DIR
or NODE_LIBRARY always wins.

Target ABI -- NODEBRIDGE_ABI=auto (default) | abi3 | abi3-310 | abi3-312 | abi3t | none:
  * abi3-310 : Stable ABI 3.10 (Py_LIMITED_API=0x030A0000) -> cp310-abi3 wheel for every
            GIL-enabled CPython >= 3.10. Instances use PyObject_HEAD (headers of 3.10/3.11
            expose it): fixed-offset payload access. Build with any GIL CPython >= 3.10.
  * abi3-312 : Stable ABI 3.12 (Py_LIMITED_API=0x030C0000) -> cp312-abi3 wheel for every
            GIL-enabled CPython >= 3.12. PEP 697 instance layout (negative basicsize +
            PyObject_GetTypeData, offset cached). Needs a build interpreter >= 3.12.
            pip prefers it over cp310-abi3 on 3.12+ (higher abi3 tag wins).
  * abi3  : (= auto on GIL builds) pick by the build interpreter: < 3.12 -> abi3-310,
            >= 3.12 -> abi3-312.
  * abi3t : Stable ABI 3.15 for abi3 *and* abi3t at once (PEP 803: Py_LIMITED_API +
            Py_TARGET_ABI3T = 0x030F0000, PEP 793 PyModExport_ hook) -> cp315-abi3.abi3t
            wheel (nodebridge.abi3t.so / .pyd). Loads on 3.15+ free-threaded *and* GIL-enabled
            interpreters; pip therefore prefers it over cp312-abi3 on GIL 3.15+. Default on
            free-threaded 3.15t+; needs a >= 3.15 build interpreter (either flavour).
            NODEBRIDGE_ABI3T_TAG=abi3t -> single cp315-abi3t tag (then only 3.15t picks it).
  * none  : version-specific build (cp3XY-cp3XY[t]); default on free-threaded 3.13t/3.14t,
            which have no Stable ABI.

Other environment knobs: NODE_SOURCE_DIR, NODE_LIBRARY, NODE_INCLUDE_DIR,
NODE_PREFER_STATIC=1, NODEBRIDGE_DEBUG=1 (debug info).
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import sysconfig
from pathlib import Path

from setuptools import Extension, setup
from setuptools.command.build_ext import build_ext

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))  # find_node (build helper, not installed)
sys.path.insert(0, str(ROOT / "tools"))

import embed_js  # noqa: E402
import fetch_libnode  # noqa: E402
from find_node import find_node, runtime_name, windows_shared_tree_available  # noqa: E402

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
GEN_DIR = ROOT / "build" / "gen"
PKG_SRC = ROOT / "src" / "nodebridge"
RUNTIME_INFO = "_node_runtime.py"

BUNDLE_ENV = "NODEBRIDGE_BUNDLE_RUNTIME"

# Python Limited API / Stable ABI. Keep in sync with src/nodebridge.cc,
# include/pywrapper.h and get_python_config.py.
ABI_ENV = "NODEBRIDGE_ABI"
ABI3_310_HEX, ABI3_310_TAG = "0x030A0000", "cp310"   # abi3, CPython >= 3.10 (PyObject_HEAD)
ABI3_312_HEX, ABI3_312_TAG = "0x030C0000", "cp312"   # abi3, CPython >= 3.12 (PEP 697)
ABI3T_HEX, ABI3T_TAG = "0x030F0000", "cp315"         # abi3 + abi3t, CPython >= 3.15
ABI_VARIANTS = {"abi3-310": (ABI3_310_HEX, ABI3_310_TAG), "abi3-312": (ABI3_312_HEX, ABI3_312_TAG),
                "abi3t": (ABI3T_HEX, ABI3T_TAG)}
FREE_THREADED = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))


def target_abi() -> str:
    """-> "abi3-310" | "abi3-312" | "abi3t" | "none" (see the module docstring)."""
    req = os.environ.get(ABI_ENV, "auto").strip().lower().replace("_", "-") or "auto"
    req = {"cp310": "abi3-310", "cp312": "abi3-312", "abi3.310": "abi3-310"}.get(req, req)
    if req not in ("auto", "abi3", "abi3-310", "abi3-312", "abi3t", "none"):
        sys.exit(f"{ABI_ENV}={req!r}: expected auto, abi3, abi3-310, abi3-312, abi3t or none")
    if req == "auto":
        if FREE_THREADED:
            return "abi3t" if sys.version_info >= (3, 15) else "none"
        req = "abi3"
    if req == "abi3":
        if FREE_THREADED:
            sys.exit(f"{ABI_ENV}=abi3 cannot be built by a free-threaded interpreter "
                     "(use abi3t on 3.15t+, or a GIL-enabled Python)")
        return "abi3-312" if sys.version_info >= (3, 12) else "abi3-310"
    if req in ("abi3-310", "abi3-312") and FREE_THREADED:
        sys.exit(f"{ABI_ENV}={req} cannot be built by a free-threaded interpreter "
                 "(abi3 does not exist there; use abi3t on 3.15t+)")
    if req == "abi3-312" and sys.version_info < (3, 12):
        sys.exit(f"{ABI_ENV}=abi3-312 needs a Python >= 3.12 build interpreter "
                 f"(running {sys.version_info[0]}.{sys.version_info[1]}); use abi3-310 there")
    if req == "abi3t" and sys.version_info < (3, 15):
        sys.exit(f"{ABI_ENV}=abi3t needs a Python >= 3.15 build interpreter "
                 f"(running {sys.version_info[0]}.{sys.version_info[1]})")
    return req


TARGET_ABI = target_abi()
USE_LIMITED_API = TARGET_ABI != "none"
LIMITED_API_HEX, LIMITED_API_TAG = ABI_VARIANTS.get(TARGET_ABI, (None, None))
LEGACY_BUNDLE_ENV = "NODEBRIDGE_BUNDLE_LIBNODE"


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def bundle_runtime() -> bool:
    """True -> copy libnode into the package. Only ever on Windows (CI / redistributable
    wheels); Linux/macOS wheels always link against the system libnode."""
    return IS_WIN and (_truthy(BUNDLE_ENV) or _truthy(LEGACY_BUNDLE_ENV))


def locate_node():
    """find_node(), optionally after fetching a prebuilt libnode (NODEBRIDGE_LIBNODE_*)."""
    if (IS_WIN and not os.environ.get("NODE_SOURCE_DIR") and not os.environ.get("NODE_LIBRARY")
            and not fetch_libnode.fetch_disabled()):
        want = fetch_libnode.explicitly_requested() or not windows_shared_tree_available()
        if want:
            root = fetch_libnode.fetch(ROOT / "build" / "libnode-prebuilt")
            os.environ["NODE_SOURCE_DIR"] = str(root)
            print(f"[nodebridge] using prebuilt libnode from {root}")
    return find_node()


def _in_system_libdir(d: str) -> bool:
    return d in ("/usr/lib", "/usr/lib64", "/lib", "/lib64") or d.startswith(("/usr/lib/", "/lib/"))


def npm_dir(node) -> str | None:
    """deps/npm of a Node.js source tree, recorded for `python -m nodebridge npm`."""
    for inc in node.include_dirs:
        cand = Path(inc).resolve().parent / "deps" / "npm"       # <root>/src -> <root>/deps/npm
        if (cand / "bin" / "npm-cli.js").exists():
            return str(cand)
    return None


def _module_glob_names(dest_dir: Path) -> list[Path]:
    return [p for pat in ("nodebridge*.pyd", "nodebridge*.so") for p in dest_dir.glob(pat)]


def remove_stale_modules(dest_dir: Path, keep: str):
    """Drop extension modules from older builds (e.g. nodebridge.cp314-win_amd64.pyd).

    Python prefers version-tagged suffixes over the abi3 one, so a leftover
    would shadow the freshly built module -- and would end up in the wheel.
    """
    for p in _module_glob_names(dest_dir):
        if p.name != keep:
            print(f"[nodebridge] removing stale extension module {p}")
            _remove(p)


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _remove(p: Path) -> bool:
    try:
        p.unlink()
        return True
    except FileNotFoundError:
        return True
    except OSError as e:
        print(f"[nodebridge] warning: cannot remove {p}: {e} (is it loaded by a running process?)")
        return False


def link_file(src: Path, dst: Path) -> str | None:
    """Make `dst` a file link to `src`: symlink, else hard link. Never copies.

    Returns a short description of what exists at dst, or None if no link
    could be created (the runtime then falls back to _node_runtime.py).
    """
    if dst.is_symlink():
        if _same_file(src, dst):
            return "symlink (up to date)"
        if not _remove(dst):
            return None
    elif dst.exists():
        if _same_file(src, dst):
            return "hard link (up to date)"
        # a stale copy (from a NODEBRIDGE_BUNDLE_RUNTIME=1 build) or an old hard link
        if not _remove(dst):
            return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(src, dst)
        return "symlink"
    except (OSError, NotImplementedError) as e:
        sym_err = e
    try:
        os.link(src, dst)  # needs the same volume
        return "hard link"
    except OSError as e:
        print(f"[nodebridge] note: could not link {dst} -> {src} "
              f"(symlink: {sym_err}; hard link: {e}); relying on {RUNTIME_INFO}")
        return None


class NodeBuildExt(build_ext):
    def get_ext_filename(self, fullname):
        name = super().get_ext_filename(fullname)
        # setuptools names the module .abi3.so when the *build* interpreter has a GIL;
        # an abi3+abi3t module must be .abi3t.so so 3.15t can import it too (GIL 3.15+
        # also looks for .abi3t.so). Windows uses plain .pyd for both.
        if TARGET_ABI == "abi3t":
            name = re.sub(r"\.abi3(?=[.-])", ".abi3t", name, count=1)
        return name

    def get_export_symbols(self, ext):
        # abi3t modules export the PEP 793 hook instead of PyInit_ (MSVC: /EXPORT:...)
        if TARGET_ABI == "abi3t":
            return ["PyModExport_" + ext.name.split(".")[-1]]
        return super().get_export_symbols(ext)

    def build_extensions(self):
        node = locate_node()
        self._node = node
        print(f"[nodebridge] Node.js {node.node_version} ({node.kind}) via {node.source}")
        print(f"[nodebridge]   ABI     : {TARGET_ABI}"
              f"{' (Py_LIMITED_API=' + LIMITED_API_HEX + ')' if USE_LIMITED_API else ''}"
              f"  ({ABI_ENV}={os.environ.get(ABI_ENV, '')!r})")
        print(f"[nodebridge]   library : {node.library}")
        print(f"[nodebridge]   includes: {node.include_dirs}")
        print(f"[nodebridge]   runtime : {'copy into package' if bundle_runtime() else 'link (not copied)'}"
              f"  ({BUNDLE_ENV}={os.environ.get(BUNDLE_ENV, '')!r})")
        if not IS_WIN and (_truthy(BUNDLE_ENV) or _truthy(LEGACY_BUNDLE_ENV)):
            print(f"[nodebridge] note: {BUNDLE_ENV} is ignored on this platform; libnode is never "
                  "bundled on Linux/macOS (it is linked from the system at run time)")
        embed_js.generate(GEN_DIR / "nodebridge_js.h")
        debug = os.environ.get("NODEBRIDGE_DEBUG", "") not in ("", "0")

        for ext in self.extensions:
            # /usr/include etc. are compiler defaults; passing them as -I breaks #include_next
            node_inc = [d for d in node.include_dirs
                        if d not in ("/usr/include", "/usr/local/include")]
            ext.include_dirs += [str(ROOT / "include"), str(GEN_DIR)] + node_inc
            ext.define_macros += [("BUILDING_NODE_EXTENSION", "1"), ("NODE_GYP_MODULE_NAME", "nodebridge")]
            ext.define_macros += node.defines
            if USE_LIMITED_API:
                ext.define_macros += [("Py_LIMITED_API", LIMITED_API_HEX)]
            if TARGET_ABI == "abi3t":
                # compile for abi3 and abi3t at the same time (PEP 803 recommendation)
                ext.define_macros += [("Py_TARGET_ABI3T", ABI3T_HEX)]
            if IS_WIN:
                ext.define_macros += [("USING_V8_SHARED", "1"), ("USING_UV_SHARED", "1"),
                                      ("NOMINMAX", None), ("WIN32_LEAN_AND_MEAN", None),
                                      ("_HAS_EXCEPTIONS", "1")]
                ext.extra_compile_args += ["/std:c++20", "/Zc:__cplusplus", "/EHsc", "/permissive-",
                                           "/utf-8", "/bigobj", "/wd4251", "/wd4244", "/wd4267"]
                if debug:
                    ext.extra_compile_args += ["/Zi"]
                    ext.extra_link_args += ["/DEBUG"]
                ext.extra_objects += [node.library]          # libnode.lib (import library)
            else:
                ext.extra_compile_args += ["-std=c++20", "-fPIC", "-Wno-unused-parameter",
                                           "-Wno-deprecated-declarations"]
                if debug:
                    ext.extra_compile_args += ["-g", "-O0"]
                if node.kind == "shared":
                    ext.extra_objects += [node.library]
                    libdir = str(Path(node.library).parent)
                    origin = "@loader_path" if IS_MAC else "$ORIGIN"
                    ext.extra_link_args += [f"-Wl,-rpath,{origin}"]
                    if IS_MAC or not _in_system_libdir(libdir):
                        # find libnode where it was built/installed (not needed for
                        # distro libraries: they are on the loader's default path)
                        ext.extra_link_args += [f"-Wl,-rpath,{libdir}"]
                else:
                    archives = [node.library] + node.extra_libraries
                    if IS_MAC:
                        ext.extra_link_args += archives + ["-framework", "CoreFoundation",
                                                           "-framework", "CoreServices",
                                                           "-framework", "Security"]
                    else:
                        ext.extra_link_args += ["-Wl,--start-group", *archives, "-Wl,--end-group",
                                                "-lpthread", "-ldl", "-lrt", "-lm"]
        super().build_extensions()

        for ext in self.extensions:
            built = Path(self.get_ext_fullpath(ext.name))
            remove_stale_modules(built.parent, built.name)
            self._ship_runtime(built.parent, in_source=False)

    def copy_extensions_to_source(self):
        # `build_ext --inplace` / editable installs: setuptools builds into build/
        # and then copies the module into src/; ship libnode there as well.
        super().copy_extensions_to_source()
        for ext in self.extensions:
            remove_stale_modules(PKG_SRC, Path(self.get_ext_filename(ext.name)).name)
        self._ship_runtime(PKG_SRC, in_source=True)

    def _runtime_files(self, node) -> list[Path]:
        if node.kind != "shared":
            return []                       # static libnode is linked into the module
        return [Path(f) for f in (node.runtime_files or [node.library])]

    def _ship_runtime(self, dest_dir: Path, in_source: bool):
        """Put libnode next to the extension (copy) or reference it (link mode).

        Always (re)writes `_node_runtime.py` describing what was done; the
        package's __init__ uses it to locate libnode.
        """
        node = getattr(self, "_node", None) or locate_node()
        self._node = node
        files = self._runtime_files(node)
        dest_dir.mkdir(parents=True, exist_ok=True)
        bundled = bundle_runtime()
        link_dirs: list[str] = []
        libnode_name = runtime_name(files[0]) if files else None

        for src in files:
            dst = dest_dir / src.name
            if bundled:
                if dst.is_symlink() or (dst.exists() and _same_file(src, dst)):
                    _remove(dst)            # a link from a previous dev build -> real copy
                if not dst.exists() or dst.stat().st_size != src.stat().st_size or \
                        dst.stat().st_mtime < src.stat().st_mtime:
                    print(f"[nodebridge] copying {src} -> {dst}")
                    shutil.copy2(src, dst)
                continue
            # link mode: never copy libnode
            if src.parent.resolve() == dest_dir.resolve():
                continue
            if not IS_WIN:
                link_dirs.append(str(src.parent.resolve()))
                continue
            if in_source:
                what = link_file(src, dst)
                if what:
                    print(f"[nodebridge] {what}: {dst} -> {src}")
            elif dst.exists() or dst.is_symlink():
                # a stale copy in build/lib would otherwise end up in the wheel
                print(f"[nodebridge] removing stale {dst} (link mode)")
                _remove(dst)
            d = str(src.parent.resolve())
            if d not in link_dirs:
                link_dirs.append(d)

        info = dest_dir / RUNTIME_INFO
        text = ("# Generated by setup.py -- do not edit.\n"
                f"# {BUNDLE_ENV}={'1' if bundled else '0'} at build time (Windows only).\n"
                f"BUNDLED = {bundled!r}\n"
                f"NODE_VERSION = {node.node_version!r}\n"
                f"LIBNODE_KIND = {node.kind!r}\n"
                f"NODE_MODULE_VERSION = {node.module_version!r}\n"
                f"LIBNODE_NAME = {libnode_name!r}   # file name the loader looks for\n"
                "# directories that contain libnode when it is not bundled\n"
                f"LIBNODE_DIRS = {link_dirs!r}\n"
                f"NPM_DIR = {npm_dir(node)!r}   # deps/npm of the Node.js source tree, if any\n")
        if not info.exists() or info.read_text(encoding="utf-8") != text:
            info.write_text(text, encoding="utf-8")

    def get_outputs(self):
        # let bdist_wheel / editable installs know about the generated file
        outs = list(super().get_outputs())
        for ext in self.extensions:
            outs.append(str(Path(self.get_ext_fullpath(ext.name)).parent / RUNTIME_INFO))
        return outs


CMDCLASS = {"build_ext": NodeBuildExt}
try:
    from setuptools.command.bdist_wheel import bdist_wheel as _bdist_wheel
except ImportError:  # setuptools < 70.1
    _bdist_wheel = None

if _bdist_wheel is not None:
    class NodeBdistWheel(_bdist_wheel):
        def get_tag(self):
            impl, abi, plat = super().get_tag()
            # The module is compiled for abi3 *and* abi3t and its file is nodebridge.abi3t.*,
            # so it loads on 3.15+ GIL and free-threaded builds. Default tag is the PEP 803
            # dual tag cp315-abi3.abi3t (pip then prefers it over cp312-abi3 on GIL 3.15+).
            # NODEBRIDGE_ABI3T_TAG=abi3t gives the single tag (only 3.15t picks it).
            if TARGET_ABI == "abi3t":
                abi = os.environ.get("NODEBRIDGE_ABI3T_TAG", "abi3.abi3t").strip() or "abi3.abi3t"
                if abi not in ("abi3t", "abi3.abi3t"):
                    sys.exit("NODEBRIDGE_ABI3T_TAG must be abi3t or abi3.abi3t")
            return impl, abi, plat

    CMDCLASS["bdist_wheel"] = NodeBdistWheel


setup(
    name="nodebridge",
    version="0.2.0",
    description="Embed Node.js in Python (isolated interpreters, ESM import support)",
    packages=["nodebridge"],
    package_dir={"": "src"},
    # find_node.py / get_python_config.py live at the repo root so the build
    # (setup.py, binding.gyp) can import them. They are in the sdist (MANIFEST.in)
    # but must not be installed: do not add them to packages or py_modules.
    py_modules=[],
    # libnode itself is shipped by NodeBuildExt (never picked up from src/, where a
    # dev build may have left a link or a stale copy).
    package_data={"nodebridge": ["*.pyi", "py.typed"]},
    exclude_package_data={"nodebridge": ["*.dll", "*.pyd", "*.so", "*.so.*", "*.dylib", "*.lib",
                                         RUNTIME_INFO]},
    ext_modules=[Extension("nodebridge.nodebridge",
                           sources=["src/nodebridge.cc", "src/nodewrapper.cc"],
                           depends=["include/nodewrapper.h", "src/js/bootstrap.js",
                                    "third_party/acorn/acorn.js", "third_party/acorn/walk.js",
                                    "tools/embed_js.py"],
                           py_limited_api=USE_LIMITED_API,
                           language="c++")],
    cmdclass=CMDCLASS,
    # tag the wheel cp310-abi3 / cp315-abi3.abi3t (stable ABI) instead of cp3XY-cp3XY
    options={"bdist_wheel": {"py_limited_api": LIMITED_API_TAG}} if USE_LIMITED_API else {},
    python_requires=">=3.10",
    zip_safe=False,
)
