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
      - node.exe of the same tree (windows_node_build releases with node.exe, or a
        local `vcbuild ... dll` tree) is copied next to libnode.dll as
        nodebridge/node.exe when bundling; in link mode its path is recorded
        (NODE_EXE in _node_runtime.py). npm lifecycle scripts / node-gyp run it.
  * Linux/macOS: libnode is NEVER bundled (NODEBRIDGE_BUNDLE_RUNTIME is ignored).
    The extension links against the system's libnode (distro libnode-dev,
    Homebrew `node`, or a build pointed to by NODE_SOURCE_DIR / NODE_LIBRARY) and
    loads it at run time through the normal loader path; the library's name, the
    Node ABI and where it was found are recorded in _node_runtime.py to give a
    precise error when it is missing. A wheel built this way needs a libnode with
    the same SONAME (libnode.so.<NODE_MODULE_VERSION>) on the target machine.
    NODE_ENV in _node_runtime.py records whether that was a custom source tree
    ('custom': its out/Release/node is used for npm scripts) or the system
    libnode ('system': node / PATH are never touched).

Node SDK (Windows): nodebridge/node/ (node-gyp --nodedir layout: include/node, Release/node.lib =
a copy of libnode.lib) is shipped in the bundled wheel AND in link mode against a local source tree
(headers from the tree's own tools/install.py --headers-only, validated copy of
<tree>/out/Release/libnode.lib; see ship_tree_sdk()). `python -m nodebridge.sdk --env` prints
npm_config_nodedir for it, so node-gyp builds link libnode.lib, never node.exe's import library.
NODEBRIDGE_BUNDLE_NODE_SDK=0 skips it, NODEBRIDGE_SDK_VALIDATE=0 downgrades the node.lib check.

Prebuilt Windows libnode: on Windows, if NODE_SOURCE_DIR / NODE_LIBRARY are unset
and no local shared tree is found, setup.py automatically downloads a trimmed
tree from Locked-chess-official/windows_node_build (default tag v26.14.0, overridable
via NODEBRIDGE_LIBNODE_TAG / _URL / _REPO / NODEBRIDGE_FETCH_LIBNODE=1) into
build/libnode-prebuilt/<tag>-<arch>/ and uses it as NODE_SOURCE_DIR.
NODEBRIDGE_FETCH_LIBNODE=0 disables the automatic fetch; an explicit NODE_SOURCE_DIR
or NODE_LIBRARY always wins.

The Python extension is built against the full CPython API (not the Stable ABI),
so each wheel is version-specific: cp310, cp311, … and free-threaded tags such as
cp314t. The Node→Python addon (pybridge) is separate and still uses the Limited API.

Other environment knobs: NODE_SOURCE_DIR, NODE_LIBRARY, NODE_INCLUDE_DIR,
NODE_PREFER_STATIC=1, NODEBRIDGE_DEBUG=1 (debug info).
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import subprocess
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
import node_dll  # noqa: E402
import vcruntime_bundle  # noqa: E402
from find_node import find_node, runtime_name, windows_shared_tree_available  # noqa: E402

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
NODE_DLL_BUILD = ROOT / "build" / "node-dll"      # scratch + node_fwd.lib (import library of node.dll)
GEN_DIR = ROOT / "build" / "gen"
PKG_SRC = ROOT / "src" / "nodebridge"
RUNTIME_INFO = "_node_runtime.py"


_SDK_HELPERS = None


def _load_sdk_helpers():
    """src/nodebridge/sdk.py by file path (stdlib only): the same import-library checks the
    `python -m nodebridge.sdk --check` command runs. The package itself is never imported here."""
    global _SDK_HELPERS
    if _SDK_HELPERS is None:
        spec = importlib.util.spec_from_file_location("_nodebridge_sdk_build", PKG_SRC / "sdk.py")
        _SDK_HELPERS = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_SDK_HELPERS)
    return _SDK_HELPERS


_DELAY_LOAD = None


def _load_delay_load():
    """src/nodebridge/_delay_load.py by file path: the Windows SDK delay-load overlay."""
    global _DELAY_LOAD
    if _DELAY_LOAD is None:
        spec = importlib.util.spec_from_file_location("_nodebridge_delay_load_build", PKG_SRC / "_delay_load.py")
        _DELAY_LOAD = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_DELAY_LOAD)
    return _DELAY_LOAD


def _apply_sdk_delay_load(sdk) -> None:
    """Windows: common.gypi of the SDK becomes the nodebridge wrapper (Node's own file is kept as
    common.node.gypi) that adds the delay-load hook libnode.dll -> node.dll -> host exe."""
    if not IS_WIN or sdk is None:
        return
    dl = _load_delay_load()
    try:
        if dl.apply_overlay(sdk):
            print(f"[nodebridge] Node SDK delay-load overlay installed in {Path(sdk) / 'include' / 'node'}")
    except OSError as e:
        print(f"[nodebridge] warning: cannot install the delay-load overlay in {sdk}: {e}")


BUNDLE_ENV = "NODEBRIDGE_BUNDLE_RUNTIME"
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


# ---------------------------------------------------------------------------
# Bundled Node.js SDK (Windows redistributable wheels): nodebridge/node/
#
#   nodebridge/node/include/node/**        Node headers, same layout as node-vX.Y.Z-headers.tar.gz
#                                          (without the OpenSSL headers, which the prebuilt lacks)
#   nodebridge/node/Release/node.lib       import library of libnode.dll (node-gyp links
#                                          it when --nodedir points at nodebridge/node)
#   nodebridge/node/node_modules/npm/**    npm + npx CLI (without npm's tests / docs / man pages)
#
# The sources are the Node.js tree that was linked against (prebuilt trimmed tree or a local
# source build). NODEBRIDGE_BUNDLE_NODE_SDK=0 disables it.
# ---------------------------------------------------------------------------
NODE_SDK_DIR = "node"
NODE_SDK_ENV = "NODEBRIDGE_BUNDLE_NODE_SDK"
_SDK_SRC_HEADERS = (
    "node.h", "node_api.h", "js_native_api.h", "js_native_api_types.h", "node_api_types.h",
    "node_buffer.h", "node_object_wrap.h", "node_version.h",
)
_SDK_NPM_SKIP = {"test", "tap-snapshots", "docs", "man", ".github"}
_SDK_MARKER = ".nodebridge-node-sdk"


def bundle_node_sdk() -> bool:
    if os.environ.get(NODE_SDK_ENV, "").strip().lower() in ("0", "false", "no", "off"):
        return False
    return bundle_runtime()


def node_tree_root(node) -> Path | None:
    """Root of the Node.js source tree (src/node.h) that `node` was found in."""
    cands: list[Path] = []
    for inc in node.include_dirs:
        p = Path(inc).resolve()
        cands += [p, p.parent, p.parent.parent, p.parent.parent.parent]
    lib = Path(node.library).resolve()
    cands += [lib.parent.parent.parent, lib.parent.parent]
    for c in cands:
        if (c / "src" / "node.h").is_file():
            return c
    return None


PREBUILT_DIR = ROOT / "build" / "libnode-prebuilt"
NODE_EXE_NAME = "node.exe" if IS_WIN else "node"


def node_env_kind(node) -> tuple[str, Path | None]:
    """('custom' | 'prebuilt' | 'system', tree root) of the Node.js nodebridge links against.

    custom   : a Node.js source tree (NODE_SOURCE_DIR / NODE_DIR, ~/node*, NODE_LIBRARY inside a
               tree; on Windows any NODE_LIBRARY)
    prebuilt : the windows_node_build zip fetched into build/libnode-prebuilt (Windows)
    system   : system / Homebrew / distro libnode (Linux/macOS). nodebridge then never
               overrides node / PATH / NODE at run time.
    """
    root = node_tree_root(node)
    if root is not None:
        try:
            root.resolve().relative_to(PREBUILT_DIR.resolve())
            return "prebuilt", root
        except ValueError:
            return "custom", root
    return ("custom" if IS_WIN else "system"), None


def tree_node_exe(node, root: Path | None) -> Path | None:
    """node(.exe) built together with libnode (same out/<config> directory), if any."""
    cands = [Path(node.library).resolve().parent / NODE_EXE_NAME]
    if root is not None:
        cands += [root / "out" / b / NODE_EXE_NAME for b in ("Release", "Debug")]
    for c in cands:
        if c.is_file() and (not IS_WIN or (c.parent / "libnode.dll").is_file()):
            return c.resolve()
    return None


def _copy_if_changed(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and dst.stat().st_size == src.stat().st_size and \
            int(dst.stat().st_mtime) >= int(src.stat().st_mtime):
        return
    shutil.copy2(src, dst)


def _sdk_header_map(root: Path) -> list[tuple[Path, str]]:
    """(source file, path under include/node) following Node's tools/install.py layout."""
    out: list[tuple[Path, str]] = []
    for name in ("config.gypi", "common.gypi"):
        if (root / name).is_file():
            out.append((root / name, name))
    for name in _SDK_SRC_HEADERS:
        if (root / "src" / name).is_file():
            out.append((root / "src" / name, name))
    for sub in ("deps/v8/include", "deps/uv/include"):
        base = root / sub
        if base.is_dir():
            for p in sorted(base.rglob("*.h")):
                out.append((p, p.relative_to(base).as_posix()))
    for name in ("zconf.h", "zlib.h"):
        if (root / "deps" / "zlib" / name).is_file():
            out.append((root / "deps" / "zlib" / name, name))
    return out


def _sdk_npm_files(npm: Path) -> list[tuple[Path, str]]:
    out: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(npm):
        d = Path(dirpath)
        if d == npm:
            dirnames[:] = [n for n in dirnames if n not in _SDK_NPM_SKIP]
        for fn in filenames:
            p = d / fn
            out.append((p, p.relative_to(npm).as_posix()))
    return out


def _sdk_marker_path(dest_pkg: Path) -> Path:
    key = hashlib.sha1(str(Path(dest_pkg).resolve()).encode("utf-8")).hexdigest()[:12]
    return ROOT / "build" / f"{_SDK_MARKER}-{key}"

def ship_node_sdk(dest_pkg: Path, node) -> Path | None:
    """Create dest_pkg/node (headers + node.lib + npm). Returns the SDK dir or None."""
    root = node_tree_root(node)
    sdk = dest_pkg / NODE_SDK_DIR
    if root is None:
        print("[nodebridge] warning: cannot locate the Node.js tree; Node headers / npm not bundled")
        return None
    headers = _sdk_header_map(root)
    npm = root / "deps" / "npm"
    npm_files = _sdk_npm_files(npm) if (npm / "bin" / "npm-cli.js").is_file() else []
    license_file = root / "LICENSE"
    has_license = license_file.is_file()
    lib = Path(node.library)
    if lib.suffix.lower() != ".lib":
        alt = lib.parent / "libnode.lib"
        lib = alt if alt.is_file() else lib
    # cache marker lives OUTSIDE the package dir (never shipped in a wheel) and does not
    # contain build-machine paths beyond the source tree root
    stamp = f"{root}|{node.node_version}|{len(headers)}|{len(npm_files)}|lic={int(has_license)}"
    if IS_WIN:
        stamp += f"|delay-load={_load_delay_load().overlay_fingerprint()}"
    marker = _sdk_marker_path(dest_pkg)
    marker.parent.mkdir(parents=True, exist_ok=True)
    if sdk.is_dir() and marker.exists() and marker.read_text(encoding="utf-8") == stamp:
        _apply_sdk_delay_load(sdk)
        print(f"[nodebridge] Node SDK up to date: {sdk}")
        return sdk
    if sdk.exists():
        shutil.rmtree(sdk)
    inc = sdk / "include" / "node"
    for src, rel in headers:
        _copy_if_changed(src, inc / rel)
    if lib.is_file() and lib.suffix.lower() == ".lib":
        # node-gyp --nodedir uses <nodedir>/$(Configuration)/<release.name>.lib on Windows
        # (Configuration = Release, release.name = node).
        _copy_if_changed(lib, sdk / "Release" / "node.lib")
    for src, rel in npm_files:
        _copy_if_changed(src, sdk / "node_modules" / "npm" / rel)
    if has_license:
        _copy_if_changed(license_file, sdk / "LICENSE")
    _apply_sdk_delay_load(sdk)
    marker.write_text(stamp, encoding="utf-8")
    print(f"[nodebridge] bundled Node SDK in {sdk}: {len(headers)} headers, "
          f"{'node.lib' if lib.is_file() else 'no node.lib'}, {len(npm_files)} npm files, "
          f"{'LICENSE' if has_license else 'no LICENSE'} (from {root})")
    if not npm_files:
        print(f"[nodebridge] warning: {npm} not found; npm is not bundled")
    return sdk


# ---------------------------------------------------------------------------
# SDK generated from a local Node.js source tree (link mode, Windows): nodebridge/node/
#
# Same layout and location as the SDK of a wheel that bundles a prebuilt libnode (see above), so
# `npm_config_nodedir=<nodebridge>/node` (python -m nodebridge.sdk --env) makes node-gyp link
# libnode.lib for every addon it compiles:
#   include/node/**     headers produced by the TREE's own tools/install.py --headers-only
#                       (never downloaded headers); copy logic + warning only if that is unusable
#   Release/node.lib    COPY of <tree>/out/Release/libnode.lib (never the tree's out/Release/node.lib,
#                       which is node.exe's import library)
#   Debug/node.lib      COPY of <tree>/out/Debug/libnode.lib, if that build exists
# Regenerated only when libnode.lib / node_version.h / config.gypi / common.gypi changed (SHA-256).
# NODEBRIDGE_BUNDLE_NODE_SDK=0 disables it, NODEBRIDGE_SDK_VALIDATE=0 only downgrades the
# "node.lib does not target libnode.dll" error to a warning.
# ---------------------------------------------------------------------------
SDK_VALIDATE_ENV = "NODEBRIDGE_SDK_VALIDATE"
_TREE_SDK_VERSION = "tree-sdk-2"   # 2: Windows delay-load overlay in include/node


def tree_sdk_wanted(node, env_kind: str, root: Path | None) -> bool:
    """Link mode on Windows against a custom shared source tree."""
    return (IS_WIN and not bundle_runtime() and node.kind == "shared" and env_kind == "custom"
            and root is not None
            and os.environ.get(NODE_SDK_ENV, "").strip().lower() not in ("0", "false", "no", "off"))


def _sha(p: Path) -> str:
    return _load_sdk_helpers().sha256_file(p)


def _tree_header_inputs(root: Path) -> str:
    parts = [_TREE_SDK_VERSION, str(root)]
    for rel in ("src/node_version.h", "config.gypi", "common.gypi", "tools/install.py"):
        f = root / rel
        parts.append(f"{rel}={_sha(f) if f.is_file() else '-'}")
    for rel in ("src/node.h", "src/node_api.h", "deps/v8/include/v8-version.h", "deps/uv/include/uv/version.h"):
        f = root / rel
        parts.append(f"{rel}={f.stat().st_size}:{f.stat().st_mtime_ns}" if f.is_file() else f"{rel}=-")
    return "\n".join(parts)


def _install_py_headers(root: Path, stage: Path) -> bool:
    """Headers into stage/include/node with the tree's tools/install.py (headers-only mode)."""
    script = root / "tools" / "install.py"
    if not script.is_file() or not (root / "config.gypi").is_file():
        return False
    try:
        if "--headers-only" not in script.read_text(encoding="utf-8", errors="replace"):
            return False                     # an install.py without the headers-only CLI
    except OSError:
        return False
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    cmd = [sys.executable, str(script), "install", "--headers-only", "--dest-dir", str(stage),
           "--prefix", "/", "--silent"]
    try:
        r = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[nodebridge] warning: {script} could not be run: {e}")
        return False
    inc = stage / "include" / "node"
    ok = r.returncode == 0 and all((inc / h).is_file() for h in ("node.h", "node_version.h", "common.gypi"))
    if not ok:
        print(f"[nodebridge] warning: {script} failed (exit {r.returncode}): "
              f"{(r.stderr or r.stdout).strip()[-400:]}")
    return ok


def _tree_headers(root: Path) -> tuple[Path, str]:
    """(directory containing include/node/..., how it was made: 'install.py' | 'copy'), cached under
    build/tree-sdk-headers/ so the in-place and the build/lib copy share one generation."""
    cache = ROOT / "build" / "tree-sdk-headers"
    stamp_file = cache / "stamp.txt"
    want = _tree_header_inputs(root)
    if (cache / "include" / "node" / "node.h").is_file() and stamp_file.is_file():
        have = stamp_file.read_text(encoding="utf-8").split("\n", 1)
        if len(have) == 2 and have[1] == want:
            return cache, have[0]
    stage = ROOT / "build" / f"tree-sdk-stage-{os.getpid()}"
    how = "install.py"
    if not _install_py_headers(root, stage):
        how = "copy"
        print(f"[nodebridge] warning: tools/install.py of {root} is unusable; copying the public headers "
              "by hand (the OpenSSL headers are not included)")
        shutil.rmtree(stage, ignore_errors=True)
        for src, rel in _sdk_header_map(root):
            _copy_if_changed(src, stage / "include" / "node" / rel)
        if not (stage / "include" / "node" / "node.h").is_file():
            shutil.rmtree(stage, ignore_errors=True)
            raise SystemExit(f"[nodebridge] error: cannot produce the Node headers of {root} "
                             "(no usable tools/install.py and no src/node.h)")
    shutil.rmtree(cache, ignore_errors=True)
    cache.parent.mkdir(parents=True, exist_ok=True)
    os.replace(stage, cache)
    stamp_file.write_text(how + "\n" + want, encoding="utf-8")
    return cache, how


def ship_tree_sdk(dest_pkg: Path, node, root: Path) -> dict | None:
    """Create dest_pkg/node from the source tree `root`. Returns the values recorded in
    _node_runtime.py (SDK_*) or None when there is nothing to ship."""
    helpers = _load_sdk_helpers()
    sdk = dest_pkg / NODE_SDK_DIR
    linked = Path(node.library)
    rel_lib = root / "out" / "Release" / "libnode.lib"
    if not rel_lib.is_file():
        rel_lib = linked if linked.name.lower() == "libnode.lib" and linked.is_file() else None
    if rel_lib is None:
        print(f"[nodebridge] warning: {root}\\out\\Release\\libnode.lib not found; no Node SDK in the package")
        return None
    libs = [("Release", rel_lib)]
    dbg = root / "out" / "Debug" / "libnode.lib"
    if dbg.is_file() and not _same_file(dbg, rel_lib):
        libs.append(("Debug", dbg))

    # node.lib must be the import library of libnode.dll: checked before anything is touched
    for cfg, lib in libs:
        msg = helpers.libnode_lib_problem(lib)
        if msg:
            if os.environ.get(SDK_VALIDATE_ENV, "").strip().lower() in ("0", "false", "no", "off"):
                print(f"[nodebridge] warning ({SDK_VALIDATE_ENV}=0): {msg}")
            else:
                raise SystemExit(f"[nodebridge] error: cannot create the Node SDK ({cfg}\\node.lib): {msg}\n"
                                 f"Rebuild Node.js with `vcbuild.bat release <arch> dll` or set "
                                 f"{SDK_VALIDATE_ENV}=0 / {NODE_SDK_ENV}=0.")

    lib_hashes = {cfg: _sha(lib) for cfg, lib in libs}
    stamp = "\n".join([_TREE_SDK_VERSION, str(root), _tree_header_inputs(root)] +
                      [f"{cfg}={lib}|{lib_hashes[cfg]}" for cfg, lib in libs])
    record = {
        "SDK_DIR": NODE_SDK_DIR, "SDK_SOURCE": "tree", "SDK_NODE_LIB_SHA256": lib_hashes["Release"],
        "SDK_TREE": str(root), "SDK_TREE_LIBNODE_LIB": str(rel_lib),
    }
    marker = _sdk_marker_path(dest_pkg)
    marker.parent.mkdir(parents=True, exist_ok=True)

    def recorded_how() -> str | None:
        """How the headers were made, when the SDK on disk matches this stamp exactly."""
        if not (sdk / "include" / "node" / "node.h").is_file() or not marker.exists():
            return None
        text, _, how_ = marker.read_text(encoding="utf-8").rpartition("\nheaders=")
        if text != stamp:
            return None
        ok = all((sdk / cfg / "node.lib").is_file() and _sha(sdk / cfg / "node.lib") == h
                 for cfg, h in lib_hashes.items())
        return how_ if ok else None

    how = recorded_how()
    if how:
        _apply_sdk_delay_load(sdk)
        print(f"[nodebridge] Node SDK (tree) up to date: {sdk}")
        return {**record, "SDK_HEADERS": how}
    headers_dir, how = _tree_headers(root)
    if sdk.exists():
        shutil.rmtree(sdk)
    sdk.mkdir(parents=True)
    shutil.copytree(headers_dir / "include", sdk / "include")
    for cfg, lib in libs:
        (sdk / cfg).mkdir(parents=True, exist_ok=True)
        shutil.copy2(lib, sdk / cfg / "node.lib")          # a copy, never a link
    _apply_sdk_delay_load(sdk)
    marker.write_text(f"{stamp}\nheaders={how}", encoding="utf-8")
    print(f"[nodebridge] Node SDK from the source tree {root} in {sdk}: headers via {how}, "
          f"{' + '.join(c + '/node.lib' for c, _ in libs)} copied from libnode.lib "
          f"(sha256 {lib_hashes['Release'][:12]})")
    return {**record, "SDK_HEADERS": how}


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


PYSHIM_SRC = ROOT / "tools" / "pyshim.c"
PYSHIM_DIRNAME = "_pyshim"


def _pyshim_current(dst: Path, src: Path) -> bool:
    try:
        return dst.is_file() and dst.stat().st_size > 0 and dst.stat().st_mtime >= src.stat().st_mtime
    except OSError:
        return False


def build_python_shims(dest_pkg: Path, arch: str | None = None) -> list[Path]:
    """Compile tools/pyshim.c into <dest_pkg>/_pyshim/{python,py}_<arch>.exe (Windows only).

    These tiny (kernel32-only) executables are the ``python.exe`` / ``python3.exe`` / ``py.exe``
    that `python -m nodebridge` puts first on PATH so child processes run the current interpreter
    (see python_shim_dir() in nodebridge/__main__.py). Built for the target architecture only
    (x64 / x86: MSVC cl.exe + link.exe through tools/node_dll.resolve_toolchain; arm64: the same
    when an ARM64 cl.exe exists, else clang-cl --target=arm64-pc-windows-msvc + lld-link from the
    VS LLVM tools, with the INCLUDE/LIB environment of vcvarsall <host>_arm64).
    Never fails the build: when no compiler is found a warning is printed and the CLI falls back
    to the PYTHON / NODE_GYP_FORCE_PYTHON environment variables.
    """
    if not IS_WIN:
        return []
    arch = arch or fetch_libnode.target_arch()
    out_dir = Path(dest_pkg) / PYSHIM_DIRNAME
    outs = [out_dir / f"python_{arch}.exe", out_dir / f"py_{arch}.exe"]
    # only the target architecture lives here
    if out_dir.is_dir():
        for old in out_dir.glob("*.exe"):
            if old not in outs:
                _remove(old)
    if all(_pyshim_current(o, PYSHIM_SRC) for o in outs):
        return outs
    if not PYSHIM_SRC.is_file():
        print(f"[nodebridge] warning: {PYSHIM_SRC} missing; python shims not built")
        return []
    work = ROOT / "build" / "pyshim" / arch
    work.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    tc = None
    try:
        tc = node_dll.resolve_toolchain(arch)
    except Exception as e:  # noqa: BLE001  (NodeDllError or OS errors)
        if arch == "arm64":
            # no ARM64 MSVC toolset: clang-cl / lld-link only need the INCLUDE / LIB paths that
            # vcvarsall <host>_arm64 sets up
            host = node_dll.host_arch()
            for inst in node_dll.vs_installations():
                vc = inst / "VC" / "Auxiliary" / "Build" / "vcvarsall.bat"
                if vc.is_file() and (inst / "VC" / "Tools" / "Llvm").is_dir():
                    tc = {"kind": "vcvarsall", "vcvarsall": str(vc),
                          "arg": node_dll.VCVARS_ARG.get((host, "arm64"), "x64_arm64"), "cl": ""}
                    break
        if tc is None:
            print(f"[nodebridge] warning: no compiler for the python shims ({arch}): {e}")
            return []
    if arch == "arm64" and tc["kind"] != "vcvarsall":
        tc = dict(tc, kind="direct-arm64")
    lines, log = ["@echo off"], []
    if tc["kind"] == "vcvarsall":
        lines += [f'call "{tc["vcvarsall"]}" {tc["arg"]} >nul', "if errorlevel 1 exit /b 101"]
        cl, link = "cl", "link"
    else:
        cl, link = f'"{tc["cl"]}"', f'"{tc["link"]}"'
    src = f'"{PYSHIM_SRC}"'
    if arch == "arm64":
        # The shim imports kernel32 only. With vcvarsall the x64 cl.exe / link.exe are on PATH as
        # well and cannot produce ARM64 code, so ARM64 always uses clang-cl + lld-link (VS LLVM
        # tools, on PATH after vcvarsall) with an explicit target; INCLUDE / LIB come from vcvarsall.
        for kind, define in (("python", ""), ("py", " -DNB_PY_LAUNCHER")):
            lines += [
                f'clang-cl --target=arm64-pc-windows-msvc /nologo /O1 /GS-{define} /c {src} /Fo:{kind}.obj',
                'if errorlevel 1 exit /b 1',
                f'lld-link /nologo /entry:nb_shim_entry /subsystem:console /nodefaultlib {kind}.obj '
                f'kernel32.lib /out:{kind}_{arch}.exe',
                'if errorlevel 1 exit /b 1',
            ]
    else:
        for kind, define in (("python", ""), ("py", " -DNB_PY_LAUNCHER")):
            lines += [
                f'{cl} /nologo /O1 /GS- /W3{define} /c {src} /Fo:{kind}.obj',
                'if errorlevel 1 exit /b 1',
                f'{link} /nologo /NODEFAULTLIB /ENTRY:nb_shim_entry /SUBSYSTEM:CONSOLE {kind}.obj '
                f'kernel32.lib /OUT:{kind}_{arch}.exe',
                'if errorlevel 1 exit /b 1',
            ]
    rc, log = node_dll._run_cmd_script(work, tc, lines, "build_pyshim.bat")
    built = [work / o.name for o in outs]
    if rc != 0 or not all(b.is_file() for b in built):
        print(f"[nodebridge] warning: building the python shims ({arch}) failed (exit {rc}); "
              "`python -m nodebridge` will rely on PYTHON / NODE_GYP_FORCE_PYTHON only")
        print(log.strip()[-2000:])
        return []
    for b, o in zip(built, outs):
        shutil.copy2(b, o)
    print(f"[nodebridge] python shims ({arch}): {', '.join(o.name for o in outs)} -> {out_dir}")
    return outs


class NodeBuildExt(build_ext):
    def build_extensions(self):
        node = locate_node()
        self._node = node
        ver = sysconfig.get_config_var("py_version_nodot") or f"{sys.version_info[0]}{sys.version_info[1]}"
        abi = sysconfig.get_config_var("SOABI") or f"cp{ver}"
        print(f"[nodebridge] Node.js {node.node_version} ({node.kind}) via {node.source}")
        print(f"[nodebridge]   ABI     : full CPython API ({abi})")
        print(f"[nodebridge]   library : {node.library}")
        print(f"[nodebridge]   includes: {node.include_dirs}")
        print(f"[nodebridge]   runtime : {'copy into package' if bundle_runtime() else 'link (not copied)'}"
              f"  ({BUNDLE_ENV}={os.environ.get(BUNDLE_ENV, '')!r})")
        if not IS_WIN and (_truthy(BUNDLE_ENV) or _truthy(LEGACY_BUNDLE_ENV)):
            print(f"[nodebridge] note: {BUNDLE_ENV} is ignored on this platform; libnode is never "
                  "bundled on Linux/macOS (it is linked from the system at run time)")
        embed_js.generate(GEN_DIR / "nodebridge_js.h")
        debug = os.environ.get("NODEBRIDGE_DEBUG", "") not in ("", "0")
        # forwarder node.dll + its import library: the extension is linked against node.dll, so the
        # loader brings node.dll (and through its forwarders libnode.dll) in with the extension.
        self._node_implib = self._prepare_node_dll(node) if IS_WIN else None

        for ext in self.extensions:
            # /usr/include etc. are compiler defaults; passing them as -I breaks #include_next
            node_inc = [d for d in node.include_dirs
                        if d not in ("/usr/include", "/usr/local/include")]
            ext.include_dirs += [str(ROOT / "include"), str(GEN_DIR)] + node_inc
            ext.define_macros += [("BUILDING_NODE_EXTENSION", "1"), ("NODE_GYP_MODULE_NAME", "nodebridge")]
            ext.define_macros += node.defines
            if IS_WIN:
                ext.define_macros += [("USING_V8_SHARED", "1"), ("USING_UV_SHARED", "1"),
                                      ("NOMINMAX", None), ("WIN32_LEAN_AND_MEAN", None),
                                      ("_HAS_EXCEPTIONS", "1")]
                ext.extra_compile_args += ["/std:c++20", "/Zc:__cplusplus", "/EHsc", "/permissive-",
                                           "/utf-8", "/bigobj", "/wd4251", "/wd4244", "/wd4267"]
                if debug:
                    ext.extra_compile_args += ["/Zi"]
                    ext.extra_link_args += ["/DEBUG"]
                # node_fwd.lib (import library of the forwarder node.dll) when it could be generated,
                # else libnode.lib (then node.dll, if any, is preloaded at run time)
                ext.extra_objects += [self._node_implib or node.library]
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
            build_python_shims(built.parent)

    def copy_extensions_to_source(self):
        # `build_ext --inplace` / editable installs: setuptools builds into build/
        # and then copies the module into src/; ship libnode there as well.
        super().copy_extensions_to_source()
        for ext in self.extensions:
            remove_stale_modules(PKG_SRC, Path(self.get_ext_filename(ext.name)).name)
        self._ship_runtime(PKG_SRC, in_source=True)
        build_python_shims(PKG_SRC)

    def _runtime_files(self, node) -> list[Path]:
        if node.kind != "shared":
            return []                       # static libnode is linked into the module
        return [Path(f) for f in (node.runtime_files or [node.library])]

    def _prepare_node_dll(self, node) -> str | None:
        """Generate the forwarder node.dll and its import library BEFORE the extension links.

        Returns the import library to link against, or None (-> libnode.lib + run-time preload).
        self._node_dll_file is the generated node.dll:
          bundled   build/node-dll/node.dll (copied into the package by _ship_runtime); a failure
                    aborts the build unless NODEBRIDGE_BUNDLE_NODE_DLL=0
          link/dev  <tree>/out/Release/node.dll beside the linked libnode.dll, regenerated only when
                    missing or its export set no longer matches libnode.dll; failures only warn."""
        self._node_dll_file = None
        self._node_dll_source = None
        files = self._runtime_files(node)
        if node.kind != "shared" or not files:
            return None
        libnode_src = files[0]
        bundled = bundle_runtime()
        if not node_dll.enabled():
            print(f"[nodebridge] {node_dll.DISABLE_ENV}=0: no node.dll; the extension links libnode.lib "
                  "(cmake-js addons such as zeromq will not load in-process)")
            return None
        if libnode_src.name.lower() != "libnode.dll":
            print(f"[nodebridge] note: runtime library is {libnode_src.name}, not libnode.dll: no node.dll")
            return None
        implib = NODE_DLL_BUILD / "node_fwd.lib"
        target = (NODE_DLL_BUILD / "node.dll") if bundled else (libnode_src.parent / "node.dll")
        try:
            state, info = node_dll.ensure_node_dll(libnode_src, target, implib)
        except (node_dll.NodeDllError, OSError, ValueError) as e:
            if bundled:
                raise SystemExit(
                    f"[nodebridge] error: cannot build the forwarder node.dll for {libnode_src}:\n{e}\n"
                    f"node.dll is produced with the MSVC tools (cl/link/lib) of the target architecture "
                    f"on Windows; if the message above is not about a missing toolset, it names the real "
                    f"cause. Set {node_dll.DISABLE_ENV}=0 to build a wheel without node.dll.")
            print(f"[nodebridge] warning: no node.dll for {libnode_src.parent} ({e}); continuing without "
                  "it: the extension links libnode.lib and cmake-js addons such as zeromq will not load "
                  f"in-process. Set {node_dll.DISABLE_ENV}=0 to silence this.")
            if node_dll.node_dll_is_current(target, libnode_src):
                # the tree already has a matching node.dll: keep it for the run-time preload fallback
                print(f"[nodebridge] note: {target} matches libnode.dll; it is preloaded at run time")
                self._node_dll_file = target
            return None
        self._node_dll_source = info.get("source")
        print(f"[nodebridge] node.dll ({state}, source: {self._node_dll_source}): {target} "
              f"({info['exports']} forwarded exports); the extension links {implib}")
        self._node_dll_file = target
        return str(implib)

    def _ship_node_dll(self, libnode_src: Path, dest_dir: Path, bundled: bool, in_source: bool):
        """Put node.dll where the loader finds it. Returns (available, recorded path for link mode).

        bundled: copied into dest_dir (nodebridge/node.dll), next to libnode.dll; never touched by the
            VC-runtime patching (it imports nothing).
        link/dev: the tree's own node.dll stays where it is (recorded as NODE_DLL; the package
            directory is added with os.add_dll_directory at import time); in-place dev builds also
            link it into the package directory like libnode.dll."""
        dst = dest_dir / "node.dll"
        src = getattr(self, "_node_dll_file", None)
        if src is None:
            if dst.exists() or dst.is_symlink():
                print(f"[nodebridge] removing stale {dst}")
                _remove(dst)
            return False, None
        if bundled:
            if dst.is_symlink() or (dst.exists() and _same_file(src, dst)):
                _remove(dst)
            _copy_if_changed(src, dst)
            print(f"[nodebridge] bundled node.dll: {src} -> {dst}")
            return True, None
        if in_source and src.parent.resolve() != dest_dir.resolve():
            what = link_file(src, dst)
            if what:
                print(f"[nodebridge] {what}: {dst} -> {src}")
        elif dst.exists() or dst.is_symlink():
            print(f"[nodebridge] removing stale {dst} (link mode)")
            _remove(dst)
        return True, str(src)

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

        # node.exe of the same build: lets npm lifecycle scripts / node-gyp run the same Node.js.
        # Windows wheels: copied next to libnode.dll (nodebridge/node.exe), so the 90 MB DLL is
        # not duplicated and the loader finds it beside the exe. Link mode: path recorded.
        # Linux/macOS: recorded only for custom source trees (never for a system libnode).
        env_kind, tree = node_env_kind(node)
        exe_src = tree_node_exe(node, tree) if (IS_WIN or env_kind == "custom") else None
        if node.kind != "shared" and IS_WIN:
            exe_src = None
        exe_dst = dest_dir / "node.exe"
        bundled_exe = False
        if IS_WIN:
            if bundled and exe_src is not None:
                if exe_dst.is_symlink():
                    _remove(exe_dst)
                _copy_if_changed(exe_src, exe_dst)
                bundled_exe = True
                print(f"[nodebridge] bundled node.exe: {exe_src} -> {exe_dst}")
            elif exe_dst.exists() or exe_dst.is_symlink():
                print(f"[nodebridge] removing stale {exe_dst}")
                _remove(exe_dst)
            if bundled and exe_src is None:
                print("[nodebridge] note: the libnode tree has no node.exe (older windows_node_build "
                      "release); the wheel has no nodebridge/node.exe and `python -m nodebridge npm` "
                      "needs NODE_SOURCE_DIR / NODEBRIDGE_NODE_EXE")
        recorded_exe = str(exe_src) if exe_src is not None and not bundled else None
        # Bundled (copy) mode: everything needed at run time is inside the package, so no
        # build-machine path is recorded (CI temp dirs, fetched trees, local checkouts).
        source_kind = env_kind               # custom / prebuilt / system, before 'bundled' replaces it
        if bundled:
            link_dirs = []
            recorded_npm = None
            recorded_exe = None
            env_kind = "bundled"
        else:
            recorded_npm = npm_dir(node)

        # node.dll: export-forwarder to libnode.dll, generated from the libnode.dll that is actually
        # linked / bundled (tools/node_dll.py). cmake-js addons (zeromq, ...) look for a module named
        # node.dll; without it they fall back to python.exe's (empty) export table and crash.
        has_node_dll, recorded_node_dll = False, None
        if IS_WIN and node.kind == "shared" and files:
            has_node_dll, recorded_node_dll = self._ship_node_dll(files[0], dest_dir, bundled, in_source)

        # VC runtime (msvcp140*, vcruntime140*): copied from the MSVC redistributable under mangled
        # names and the bundled binaries are patched to import the mangled names, so no other
        # msvcp140.dll (PATH, another package) can be picked up. See tools/vcruntime_bundle.py.
        vcruntime_dlls: list[str] = []
        if IS_WIN and bundled and vcruntime_bundle.enabled():
            try:
                bins = [dest_dir / "libnode.dll", dest_dir / "node.exe"] + sorted(dest_dir.glob("nodebridge*.pyd"))
                for b_ in bins:
                    if b_.is_file() and not b_.is_symlink() and b_.stat().st_nlink > 1:
                        # never patch a hard link: it would also modify the original build output
                        tmp_copy = b_.with_name(b_.name + ".nbcopy")
                        shutil.copy2(b_, tmp_copy)
                        _remove(b_)
                        os.replace(tmp_copy, b_)
                vcruntime_dlls = vcruntime_bundle.bundle_vcruntime(
                    dest_dir, fetch_libnode.target_arch(), [b_ for b_ in bins if b_.is_file()])
            except vcruntime_bundle.VCRuntimeError as e:
                raise SystemExit(f"[nodebridge] error: {e}")
        elif IS_WIN and not bundled:
            for stale in dest_dir.glob("*.dll"):
                if vcruntime_bundle.MANGLED_RE.match(stale.name):
                    print(f"[nodebridge] removing stale {stale.name} (link mode)")
                    _remove(stale)

        # Node SDK (nodebridge/node/, node-gyp --nodedir layout): bundled -> from the fetched/linked tree
        # incl. npm; link mode against a source tree -> generated from that tree (headers via the
        # tree's tools/install.py, Release/node.lib = copy of libnode.lib). See ship_tree_sdk().
        sdk = dest_dir / NODE_SDK_DIR
        sdk_rec = {"SDK_DIR": None, "SDK_SOURCE": None, "SDK_NODE_LIB_SHA256": None,
                   "SDK_TREE": None, "SDK_TREE_LIBNODE_LIB": None, "SDK_HEADERS": None}
        if bundle_node_sdk():
            if ship_node_sdk(dest_dir, node) is not None:
                own_lib = sdk / "Release" / "node.lib"
                sdk_rec.update(SDK_DIR=NODE_SDK_DIR,
                               SDK_SOURCE="download" if source_kind == "prebuilt" else "tree",
                               SDK_NODE_LIB_SHA256=_sha(own_lib) if own_lib.is_file() else None,
                               SDK_HEADERS="copy")
        elif tree_sdk_wanted(node, source_kind, tree):
            sdk_rec.update(ship_tree_sdk(dest_dir, node, tree) or {})
        if sdk_rec["SDK_DIR"] is None and sdk.exists() and _sdk_marker_path(dest_dir).exists():
            shutil.rmtree(sdk)          # NODEBRIDGE_BUNDLE_NODE_SDK=0 / nothing to ship any more

        info = dest_dir / RUNTIME_INFO
        text = ("# Generated by setup.py -- do not edit.\n"
                f"# {BUNDLE_ENV}={'1' if bundled else '0'} at build time (Windows only).\n"
                f"BUNDLED = {bundled!r}\n"
                f"NODE_VERSION = {node.node_version!r}\n"
                f"LIBNODE_KIND = {node.kind!r}\n"
                f"NODE_MODULE_VERSION = {node.module_version!r}\n"
                f"LIBNODE_NAME = {libnode_name!r}   # file name the loader looks for\n"
                "# directories that contain libnode when it is not bundled (link/dev mode only)\n"
                f"LIBNODE_DIRS = {link_dirs!r}\n"
                f"NPM_DIR = {recorded_npm!r}   # deps/npm of the Node.js source tree (link/dev mode only)\n"
                "# bundled = libnode copied into the package (no external paths recorded),\n"
                "# custom = Node.js source tree, prebuilt = fetched windows_node_build zip,\n"
                "# system = system/Homebrew/distro libnode (node / PATH are then never overridden)\n"
                f"NODE_ENV = {env_kind!r}\n"
                f"NODE_EXE = {recorded_exe!r}   # node executable of the linked tree (link mode)\n"
                f"BUNDLED_NODE_EXE = {bundled_exe!r}   # nodebridge/node.exe shipped in the package\n"
                "# mangled VC runtime DLLs copied next to libnode.dll (bundled mode)\n"
                f"VCRUNTIME_DLLS = {vcruntime_dlls!r}\n"
                "# forwarder node.dll (see tools/node_dll.py): shipped as nodebridge/node.dll (bundled)\n"
                f"HAS_NODE_DLL = {bool(bundled and has_node_dll)!r}\n"
                "# where node.dll came from: shipped-node.dll+node_fwd.lib / shipped-node.dll (beside libnode.dll in the tree / prebuilt\n"
                "# release), node.def (Node's own gen_node_def output), generated (from libnode's exports)\n"
                f"NODE_DLL_SOURCE = {getattr(self, '_node_dll_source', None)!r}\n"
                "# link/dev mode: node.dll generated beside the linked tree's libnode.dll\n"
                f"NODE_DLL = {recorded_node_dll!r}\n"
                "# True: the extension imports node.dll (linked against its import library), so it is\n"
                "# loaded by the loader and needs no run-time preload; False: it imports libnode.dll\n"
                f"LINKS_NODE_DLL = {bool(has_node_dll and getattr(self, '_node_implib', None))!r}\n"
                "# Node SDK shipped in the package (python -m nodebridge.sdk): path relative to the package,\n"
                "# 'download' (prebuilt libnode release) | 'tree' (local source tree; SDK_TREE and\n"
                "# SDK_TREE_LIBNODE_LIB are recorded in link mode only, to detect a stale SDK),\n"
                "# SHA-256 of Release/node.lib (= copy of libnode.lib), how the headers were made\n"
                f"SDK_DIR = {sdk_rec['SDK_DIR']!r}\n"
                f"SDK_SOURCE = {sdk_rec['SDK_SOURCE']!r}\n"
                f"SDK_NODE_LIB_SHA256 = {sdk_rec['SDK_NODE_LIB_SHA256']!r}\n"
                f"SDK_TREE = {sdk_rec['SDK_TREE']!r}\n"
                f"SDK_TREE_LIBNODE_LIB = {sdk_rec['SDK_TREE_LIBNODE_LIB']!r}\n"
                f"SDK_HEADERS = {sdk_rec['SDK_HEADERS']!r}\n")
        if not info.exists() or info.read_text(encoding="utf-8") != text:
            info.write_text(text, encoding="utf-8")

    def get_outputs(self):
        # let bdist_wheel / editable installs know about the generated file
        outs = list(super().get_outputs())
        for ext in self.extensions:
            outs.append(str(Path(self.get_ext_fullpath(ext.name)).parent / RUNTIME_INFO))
        return outs


CMDCLASS = {"build_ext": NodeBuildExt}


setup(
    name="nodebridge",
    version="0.5.0",
    description="Embed Node.js in Python (isolated interpreters, ESM import support)",
    long_description=(ROOT / "README.md").read_text(encoding="utf-8"),
    long_description_content_type="text/markdown",
    url="https://github.com/Locked-chess-official/node_python_bridge",
    project_urls={
        "Homepage": "https://github.com/Locked-chess-official/node_python_bridge",
        "Source": "https://github.com/Locked-chess-official/node_python_bridge",
        "Issues": "https://github.com/Locked-chess-official/node_python_bridge/issues",
    },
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
                           language="c++")],
    cmdclass=CMDCLASS,
    python_requires=">=3.10",
    zip_safe=False,
)
