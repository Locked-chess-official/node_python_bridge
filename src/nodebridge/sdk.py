"""The Node.js SDK that node-gyp should compile native addons against (``--nodedir``).

    python -m nodebridge.sdk                       what / where the SDK is
    python -m nodebridge.sdk --print-nodedir       absolute path of the SDK directory
    python -m nodebridge.sdk --env                 npm_config_nodedir=<dir>
    python -m nodebridge.sdk --env --shell powershell|cmd|bash     set-commands for that shell
    python -m nodebridge.sdk --check               verify layout / node.lib target / staleness (exit 1 on problems)

    PowerShell:  python -m nodebridge.sdk --env --shell powershell | Invoke-Expression
    cmd.exe:     for /f "delims=" %i in ('python -m nodebridge.sdk --env --shell cmd') do %i
    bash:        eval "$(python -m nodebridge.sdk --env --shell bash)"

With ``npm_config_nodedir`` set, every ``npm install`` / ``npm rebuild`` / ``node-gyp rebuild`` that compiles
from source links ``<nodedir>\\Release\\node.lib``. In this SDK that file is a copy of **libnode.lib** (the
import library of libnode.dll), never the import library of node.exe, so the addon imports libnode.dll and
loads in node.exe (shared build) *and* in python.exe.

Layout (the same in the wheel that bundles a prebuilt libnode and in a build against a local source tree):

    <nodebridge>/node/include/node/**      headers (+ common.gypi / config.gypi)
    <nodebridge>/node/Release/node.lib     copy of libnode.lib
    <nodebridge>/node/Debug/node.lib       copy of a Debug build's libnode.lib (source tree builds with one)
    <nodebridge>/node/node_modules/npm/**  npm (bundled wheels only)

Source-tree builds produce the headers with the tree's own tools/install.py (``--headers-only``) and copy
(not link) <tree>/out/Release/libnode.lib; _node_runtime.py records where the SDK came from
(SDK_SOURCE = 'tree' | 'download') and the SHA-256 of Release/node.lib so a SDK that no longer matches the
tree is reported as stale (reinstall nodebridge).

Python API:  get_nodedir(), npm_env(), check(), info().
This module only uses the standard library; setup.py also loads it by file path (for the same checks).
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import warnings
from pathlib import Path

try:  # not available when setup.py loads this file by path, or in a plain source checkout
    from . import _node_runtime as _rt
except ImportError:
    _rt = None

NODEDIR_ENV = "npm_config_nodedir"
SDK_DIRNAME = "node"
LIBNODE_DLL = "libnode.dll"
REQUIRED_HEADERS = ("node.h", "node_api.h", "node_version.h", "v8.h", "uv.h")
GYPI_FILES = ("common.gypi", "config.gypi")
_IMPORT_MEMBER_RE = re.compile(rb"\x00([A-Za-z0-9_\-]+\.(?:dll|exe))\x00", re.I)


def _is_win() -> bool:
    return sys.platform == "win32"


def _runtime(name: str, default=None):
    return getattr(_rt, name, default) if _rt is not None else default


def _pkg_dir() -> Path:
    return Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# helpers shared with setup.py
# ---------------------------------------------------------------------------
def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def import_lib_targets(path: str | Path) -> set[str]:
    """DLL / EXE names the import members of a COFF import library point to (lower case).

    libnode.lib -> {'libnode.dll'}; node.exe's own node.lib -> {'node.exe'}; a static library -> set()."""
    data = Path(path).read_bytes()
    return {m.decode("ascii").lower() for m in _IMPORT_MEMBER_RE.findall(data)}


def libnode_lib_problem(path: str | Path) -> str | None:
    """None if `path` is an import library of libnode.dll, else a message that says why not."""
    try:
        targets = import_lib_targets(path)
    except OSError as e:
        return f"cannot read {path}: {e}"
    if targets == {LIBNODE_DLL}:
        return None
    if not targets:
        return (f"{path} is not an import library of {LIBNODE_DLL} (no import members found; "
                "is it a static library?)")
    return (f"{path} imports {', '.join(sorted(targets))}, not only {LIBNODE_DLL}: addons linked against "
            "it would not load in python.exe (a node.exe import library must never be used)")


# ---------------------------------------------------------------------------
# resolution
# ---------------------------------------------------------------------------
def get_nodedir(*, warn: bool = True) -> str | None:
    """Absolute path of the SDK directory for ``npm_config_nodedir`` / ``--nodedir``, or None.

    Same resolution as nodebridge.node_dir() ($NODEBRIDGE_NODE_DIR, the SDK of the source tree nodebridge
    was built against, the SDK in the package). warn=True emits a RuntimeWarning when the package SDK was
    built from a source tree whose libnode.lib has changed since (stale SDK: reinstall nodebridge)."""
    from . import node_dir
    d = node_dir()
    if d and warn:
        for p in stale_problems(d):
            warnings.warn(f"nodebridge SDK {d}: {p}", RuntimeWarning, stacklevel=2)
    return d


def npm_env(nodedir: str | os.PathLike | None = None) -> dict[str, str]:
    """{'npm_config_nodedir': <sdk dir>} to merge into the environment of npm / node-gyp subprocesses
    ({} when there is no SDK)."""
    d = str(nodedir) if nodedir else get_nodedir()
    return {NODEDIR_ENV: d} if d else {}


def _is_package_sdk(nodedir: Path) -> bool:
    try:
        return nodedir.resolve() == (_pkg_dir() / (_runtime("SDK_DIR") or SDK_DIRNAME)).resolve()
    except OSError:
        return False


def stale_problems(nodedir: str | os.PathLike | None = None) -> list[str]:
    """Why the package SDK (built from a Node.js source tree) no longer matches that tree; [] when it is
    fresh, was not built from a tree, or `nodedir` is some other directory."""
    if _runtime("SDK_SOURCE") != "tree" or not _runtime("SDK_TREE"):
        return []
    sdk = _pkg_dir() / (_runtime("SDK_DIR") or SDK_DIRNAME)
    if nodedir is not None and not _is_package_sdk(Path(nodedir)):
        return []
    probs: list[str] = []
    recorded = _runtime("SDK_NODE_LIB_SHA256")
    own = sdk / "Release" / "node.lib"
    if not own.is_file():
        probs.append(f"{own} is missing")
    elif recorded and sha256_file(own) != recorded:
        probs.append(f"{own} was modified after the build (SHA-256 differs from _node_runtime.SDK_NODE_LIB_SHA256)")
    tree_lib = _runtime("SDK_TREE_LIBNODE_LIB")
    if tree_lib:
        if not Path(tree_lib).is_file():
            probs.append(f"{tree_lib} (the libnode.lib the SDK was copied from) no longer exists")
        elif recorded and sha256_file(tree_lib) != recorded:
            probs.append(f"{tree_lib} changed since the SDK was built (stale SDK: rebuild / reinstall "
                         "nodebridge, e.g. `python compile.py` or `pip install .`)")
    tree_ver = Path(_runtime("SDK_TREE")) / "src" / "node_version.h"
    own_ver = sdk / "include" / "node" / "node_version.h"
    try:
        if tree_ver.is_file() and own_ver.is_file() and tree_ver.read_bytes() != own_ver.read_bytes():
            probs.append(f"{tree_ver} differs from the SDK's node_version.h (stale SDK: reinstall nodebridge)")
    except OSError:
        pass
    return probs


def check(nodedir: str | os.PathLike | None = None) -> list[str]:
    """Problems of an SDK directory (default: get_nodedir()); [] when it is usable.

    Headers (+ common.gypi / config.gypi) must exist; on Windows Release/node.lib (and Debug/node.lib if
    present) must be an import library of libnode.dll; the package SDK must not be stale."""
    probs: list[str] = []
    if nodedir is None:
        nodedir = get_nodedir(warn=False)
        if nodedir is None:
            return ["no Node SDK found (no nodebridge/node in the package, no source tree recorded; "
                    "set NODEBRIDGE_NODE_DIR)"]
    d = Path(nodedir)
    if not d.is_dir():
        return [f"{d} is not a directory"]
    inc = d / "include" / "node"
    for h in REQUIRED_HEADERS:
        if not (inc / h).is_file():
            probs.append(f"missing header {inc / h}")
    for g in GYPI_FILES:
        if not (inc / g).is_file():
            probs.append(f"missing {inc / g} (node-gyp needs it in include/node when --nodedir is not a source tree)")
    if _is_win():
        rel = d / "Release" / "node.lib"
        if not rel.is_file():
            probs.append(f"missing {rel} (node-gyp links <nodedir>\\Release\\node.lib)")
        for lib in (rel, d / "Debug" / "node.lib"):
            if lib.is_file():
                msg = libnode_lib_problem(lib)
                if msg:
                    probs.append(msg)
    probs += stale_problems(d)
    return probs


def info() -> dict:
    """What nodebridge knows about its SDK (all JSON-serialisable)."""
    d = get_nodedir(warn=False)
    return {
        "nodedir": d,
        "package_sdk": str(_pkg_dir() / (_runtime("SDK_DIR") or SDK_DIRNAME)),
        "sdk_source": _runtime("SDK_SOURCE"),
        "headers_from": _runtime("SDK_HEADERS"),
        "tree": _runtime("SDK_TREE"),
        "tree_libnode_lib": _runtime("SDK_TREE_LIBNODE_LIB"),
        "node_lib_sha256": _runtime("SDK_NODE_LIB_SHA256"),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def format_env(nodedir: str, shell: str | None = None) -> str:
    """`npm_config_nodedir=<dir>` (shell=None) or a set-command for powershell / cmd / bash."""
    if shell is None:
        return f"{NODEDIR_ENV}={nodedir}"
    if shell == "powershell":
        return f"$env:{NODEDIR_ENV} = '{nodedir.replace(chr(39), chr(39) * 2)}'"
    if shell == "cmd":
        return f'set "{NODEDIR_ENV}={nodedir}"'
    if shell == "bash":
        posix = nodedir.replace("\\", "/")
        return f"export {NODEDIR_ENV}='{posix.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'"
    raise ValueError(f"unknown shell {shell!r}")


def _main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m nodebridge.sdk", description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--print-nodedir", action="store_true", help="print the absolute SDK directory")
    g.add_argument("--env", action="store_true", help=f"print {NODEDIR_ENV}=<dir>")
    g.add_argument("--check", action="store_true",
                   help="verify headers, Release/node.lib -> libnode.dll, staleness; exit 1 on problems")
    ap.add_argument("--shell", choices=("powershell", "cmd", "bash"),
                    help="with --env: print a set-command for this shell instead of NAME=value")
    ap.add_argument("--nodedir", help="check this directory instead of the resolved SDK")
    a = ap.parse_args(argv)
    if a.shell and not a.env:
        ap.error("--shell is only valid with --env")
    if a.check:
        d = a.nodedir or get_nodedir(warn=False)
        problems = check(d) if d else check()
        print(f"nodedir: {d}")
        if problems:
            for p in problems:
                print(f"PROBLEM: {p}", file=sys.stderr)
            return 1
        print("OK: headers present" + ("; Release/node.lib is an import library of libnode.dll"
                                        if _is_win() else "") + "; not stale")
        return 0
    d = a.nodedir or get_nodedir()
    if a.print_nodedir or a.env:
        if not d:
            print("nodebridge: no Node SDK available (build nodebridge against a Node.js source tree or a "
                  "prebuilt libnode, or set NODEBRIDGE_NODE_DIR)", file=sys.stderr)
            return 1
        d = str(Path(d).resolve())
        print(d if a.print_nodedir else format_env(d, a.shell))
        return 0
    for k, v in info().items():
        print(f"{k}: {v}")
    return 0 if d else 1


if __name__ == "__main__":
    sys.exit(_main())