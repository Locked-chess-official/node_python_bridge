"""``python -m nodebridge`` -- a small ``node`` CLI on top of the embedded Node.js.

    python -m nodebridge script.js [args...]     run a script (CommonJS or ESM, like `node script.js`)
    python -m nodebridge -e "console.log(1+1)"   evaluate code
    python -m nodebridge -p "process.version"    evaluate and print the result
    python -m nodebridge -                       read the script from stdin
    python -m nodebridge -v                      Node.js version
    python -m nodebridge npm install left-pad    run npm  (also: npx)

process.argv is [<python>, <absolute script path>, args...] and the exit status
follows node: process.exit(n) / process.exitCode, 1 for an uncaught exception.
Node options (--flags) are not supported. For `npm`/`npx` the npm CLI is looked
up in $NODEBRIDGE_NPM_CLI, $NODEBRIDGE_NODE_DIR/node_modules/npm, the npm bundled in the
wheel (nodebridge/node/node_modules/npm), the path recorded at build time,
$NODE_SOURCE_DIR/deps/npm and next to a `node`/`npm` found on PATH (see find_npm_cli()).
When the bundled Node SDK exists, only the two NODEBRIDGE_* overrides come before it, so a
local Node.js / npm is never picked up silently.

npm lifecycle scripts and node-gyp run a real ``node`` executable (see find_node_exe()).
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

USAGE = """\
usage: python -m nodebridge [-e CODE | -p CODE | -v | -h] [script.js | -] [args ...]
       python -m nodebridge npm|npx [args ...]

  script.js      run a CommonJS/ES module like `node script.js args...`
  -              read the script from stdin
  -e, --eval     evaluate CODE            -p, --print   evaluate CODE and print the result
  -v, --version  print the Node.js version
  npm, npx       run the npm / npx CLI inside the embedded Node.js
                 (bundled npm first; override with $NODEBRIDGE_NPM_CLI or $NODEBRIDGE_NODE_DIR)
"""


def _runtime_info():
    try:
        from . import _node_runtime as rt
        return rt
    except ImportError:
        return None


def _is_npm_cli(p: Path, name: str) -> bool:
    return p.is_file() and p.name.startswith(name)


def _bundled_npm_dir() -> Path:
    """nodebridge/node/node_modules/npm inside this package (present in bundled wheels)."""
    return Path(__file__).resolve().parent / "node" / "node_modules" / "npm"


def find_npm_cli(tool: str = "npm") -> Path | None:
    """Locate npm-cli.js (tool='npm') or npx-cli.js (tool='npx')."""
    script = f"{tool}-cli.js"
    cands: list[Path] = []

    def add_pkg_dir(d):  # <...>/node_modules/npm  or  <...>/deps/npm
        cands.append(Path(d) / "bin" / script)

    # 1. explicit overrides: $NODEBRIDGE_NPM_CLI, then $NODEBRIDGE_NODE_DIR
    env = os.environ.get("NODEBRIDGE_NPM_CLI")
    if env:
        p = Path(env)
        if p.is_dir():
            add_pkg_dir(p if (p / "bin").is_dir() else p / "node_modules" / "npm")
        else:
            cands.append(p.with_name(script) if p.name.startswith(("npm-cli", "npx-cli")) else p)
    explicit_sdk = os.environ.get("NODEBRIDGE_NODE_DIR")
    if explicit_sdk:
        add_pkg_dir(Path(explicit_sdk).expanduser() / "node_modules" / "npm")
    # 2. npm bundled in the wheel: nodebridge/node/node_modules/npm
    add_pkg_dir(_bundled_npm_dir())
    # 3. fallbacks (build machine / local Node.js) -- reached only if 1. and 2. have no npm;
    #    never a recorded path in bundled wheels
    rec = _recorded("NPM_DIR")
    if rec:
        add_pkg_dir(rec)
    for var in ("NODE_SOURCE_DIR", "NODE_DIR"):
        if os.environ.get(var):
            add_pkg_dir(Path(os.environ[var]) / "deps" / "npm")
    # next to a node / npm installation on PATH
    for exe in (shutil.which("npm"), shutil.which("node"), shutil.which("nodejs")):
        if not exe:
            continue
        real = Path(exe).resolve()
        for base in {Path(exe).parent, real.parent}:
            add_pkg_dir(base / "node_modules" / "npm")               # Windows layout
            add_pkg_dir(base.parent / "lib" / "node_modules" / "npm")  # Unix prefix
            add_pkg_dir(base.parent / "libexec" / "lib" / "node_modules" / "npm")  # Homebrew
        if real.name == script:
            cands.append(real)
    for c in cands:
        if c.is_file():
            return c.resolve()
    return None


def _run(argv_after_exe: list[str], code: str, *, filename: str | None = None,
         print_result: bool = False, prelude: str | None = None) -> int:
    import nodebridge
    from nodebridge import JSError, NodeInterpreter

    js = None
    try:
        js = NodeInterpreter(cwd=os.getcwd(), argv=argv_after_exe)
        try:
            if prelude:
                js.run(prelude, filename="[nodebridge prelude]")
            result = js.run(code, filename=filename, await_result=True)
            if print_result:
                if isinstance(result, nodebridge.NodeObject):
                    result = js.run("(v) => require('util').inspect(v)")(result)
                elif isinstance(result, str):
                    pass
                elif result is None:
                    result = "undefined"
                elif isinstance(result, bool):
                    result = "true" if result else "false"
                print(result)
            # emulate node's event loop tail: run to completion, 'beforeExit', run again
            js.spin_event_loop()
            js.run("process.emit('beforeExit', process.exitCode ?? 0)")
            js.spin_event_loop()
            code_ = js.run("process.exitCode")
            return int(code_) if isinstance(code_, (int, float)) and code_ else 0
        except JSError as e:
            sys.stdout.flush()
            print(e.js_stack or f"{e.js_name}: {e.js_message}", file=sys.stderr)
            return 1
        except RuntimeError as e:
            # process.exit(n) stops the interpreter
            if js is not None and js.exit_code is not None:
                return js.exit_code
            print(f"nodebridge: {e}", file=sys.stderr)
            return 1
    finally:
        if js is not None:
            try:
                js.close()
            except Exception:  # noqa: BLE001
                pass


def run_file(path: str, args: list[str], *, prelude: str | None = None) -> int:
    p = Path(path)
    if not p.is_absolute():
        p = Path(os.getcwd()) / p
    resolved = None
    for cand in (p, *(p.with_name(p.name + ext) for ext in (".js", ".cjs", ".mjs", ".json"))):
        if cand.is_file():
            resolved = cand
            break
    if resolved is None and (p / "package.json").is_file():
        resolved = p
    if resolved is None and (p / "index.js").is_file():
        resolved = p / "index.js"
    if resolved is None:
        print(f"nodebridge: Cannot find module '{p}'", file=sys.stderr)
        return 1
    resolved = Path(os.path.normpath(resolved))
    # Module.runMain() runs process.argv[1] with node's own entry-point logic
    # (CJS/ESM detection, require.main === module).
    return _run([str(resolved), *args], "require('module').runMain()", filename="[nodebridge main]",
                prelude=prelude)


_NODEDIR_ENV_RE = re.compile(r"^(npm_config_nodedir|npm_package_config_node_gyp_nodedir)$", re.I)


def run_npm(tool: str, args: list[str]) -> int:
    cli = find_npm_cli(tool)
    if cli is None:
        print(f"nodebridge: cannot find {tool}-cli.js. Set NODEBRIDGE_NPM_CLI to npm-cli.js (or the npm "
              "package directory), set NODE_SOURCE_DIR to a Node.js source tree (deps/npm), or put a Node.js "
              "installation (node + npm) on PATH.", file=sys.stderr)
        return 127
    if _is_win() and find_node_exe() is None:
        print(f"nodebridge: no node.exe found for npm lifecycle scripts / node-gyp.\n"
              f"{_node_exe_hint()}", file=sys.stderr)
        return 127
    exe = prepare_npm_env(args)
    prelude = None
    if exe is not None:
        # npm sets NODE / npm_node_execpath for lifecycle scripts from process.execPath and
        # resolves process.argv[0] with `which`; both are python here. Report node instead.
        import json
        lit = json.dumps(str(exe))
        prelude = f"process.argv[0] = {lit}; process.execPath = {lit};"
    return run_file(str(cli), args, prelude=prelude)


def _has_nodedir_arg(args: list[str]) -> bool:
    return any(a == "--nodedir" or a.startswith("--nodedir=") for a in args)


def _npm_nodedir() -> str | None:
    """SDK directory node-gyp should compile native addons against, or None.

    Same as node_dir(): $NODEBRIDGE_NODE_DIR, else the generated SDK of the custom Node.js tree
    that node_exe() comes from ($NODE_SOURCE_DIR / $NODE_DIR / build-time custom tree), else the
    SDK bundled in the wheel (nodebridge/node/). An ambient npm_config_nodedir is not used.
    """
    from . import node_dir
    return node_dir()


def _prepend_path(directory: str) -> None:
    """Put *directory* first on PATH (every case variant of the variable on Windows)."""
    keys = [k for k in os.environ if k.upper() == "PATH"] or ["PATH"]
    parts: list[str] = []
    for k in keys:
        for d in os.environ.get(k, "").split(os.pathsep):
            if d and os.path.normcase(d.rstrip("\\/")) != os.path.normcase(directory.rstrip("\\/")) \
                    and d not in parts:
                parts.append(d)
    value = os.pathsep.join([directory, *parts])
    for k in keys:
        os.environ[k] = value


def _is_win() -> bool:
    return sys.platform == "win32"


def _exe_name() -> str:
    return "node.exe" if _is_win() else "node"


def _runtime_bundled() -> bool:
    """True if libnode (and the Node SDK / node.exe) were copied into the package at build time."""
    rt = _runtime_info()
    return bool(getattr(rt, "BUNDLED", False)) if rt else False


def _recorded(name: str):
    """A build-time path recorded in _node_runtime.py (link/dev mode only).

    Bundled wheels never use recorded paths: they resolve package-relative locations only
    (nodebridge/libnode.dll, nodebridge/node.exe, nodebridge/node/...). Recorded paths that do
    not exist on this machine (e.g. a CI build directory) are ignored as well.
    """
    rt = _runtime_info()
    if rt is None or _runtime_bundled():
        return None
    v = getattr(rt, name, None)
    if not v:
        return None
    if isinstance(v, (list, tuple)):
        return [d for d in v if Path(d).exists()]
    return v if Path(v).exists() else None


def _node_env_kind() -> str:
    """How the extension was built: 'bundled' (copied into the package), 'custom' (a Node.js
    source tree), 'prebuilt' (the fetched windows_node_build tree, Windows) or 'system'
    (system / Homebrew / distro libnode)."""
    if _runtime_bundled():
        return "bundled"
    rt = _runtime_info()
    kind = getattr(rt, "NODE_ENV", None) if rt else None
    if kind:
        return kind
    return "prebuilt" if _is_win() else "system"


def _usable_node_exe(p: Path) -> Path | None:
    """p if it is a node executable whose libnode sits beside it (shared build) or a
    self-contained executable (Unix static build; libnode found through rpath)."""
    if not p.is_file():
        return None
    if _is_win() and not (p.parent / "libnode.dll").is_file():
        return None
    return p.resolve()


def _bundled_node_exe() -> Path:
    """nodebridge/node.exe shipped in Windows wheels (next to nodebridge/libnode.dll)."""
    return Path(__file__).resolve().parent / "node.exe"


def _tree_node_exes(root: Path):
    for build in ("Release", "Debug"):
        yield Path(root) / "out" / build / _exe_name()


def _tree_of_exe(exe: Path) -> Path | None:
    """<tree> if exe is <tree>/out/Release|Debug/node(.exe) and <tree> is a Node.js source tree."""
    out = exe.parent
    if out.name in ("Release", "Debug") and out.parent.name == "out":
        tree = out.parent.parent
        if (tree / "src" / "node.h").is_file():
            return tree
    return None


def _is_prebuilt_tree(tree: Path) -> bool:
    return "libnode-prebuilt" in {part.lower() for part in tree.parts}


def node_exe_source() -> tuple[Path | None, Path | None]:
    """(node executable, custom Node.js source tree it comes from).

    Windows:
      1. $NODEBRIDGE_NODE_EXE (a node.exe with libnode.dll beside it)
      2. the configured local Node.js tree: $NODE_SOURCE_DIR / $NODE_DIR -> out/Release/node.exe
      3. the tree the extension was linked against at build time (_node_runtime.NODE_EXE)
      4. node.exe bundled in the wheel (nodebridge/node.exe, next to nodebridge/libnode.dll)
    The tree is returned for 1-3 when the executable lies in <tree>/out/<config> of a Node.js
    source tree. An executable inside the fetched build/libnode-prebuilt tree (the release the
    wheel bundles) counts as the bundled one: no tree, so the bundled SDK is used.
    Linux/macOS: only when the extension was built against a custom Node.js tree
      (_node_runtime.NODE_ENV == 'custom'); the same order 1-3 applies (``node``). With a
      system / Homebrew / distro libnode this returns (None, None) and nothing is overridden.
    A node on PATH is never used.
    """
    if not _is_win() and _node_env_kind() != "custom":
        return None, None
    cands: list[Path] = []
    env = os.environ.get("NODEBRIDGE_NODE_EXE")
    if env:
        cands.append(Path(env).expanduser())
    for var in ("NODE_SOURCE_DIR", "NODE_DIR"):
        if os.environ.get(var):
            cands += _tree_node_exes(Path(os.environ[var]).expanduser())
    rec = _recorded("NODE_EXE")
    if rec:
        cands.append(Path(rec))
    if _is_win():
        cands.append(_bundled_node_exe())
    for c in cands:
        hit = _usable_node_exe(c)
        if hit:
            tree = _tree_of_exe(hit)
            if tree is not None and _is_prebuilt_tree(tree):
                tree = None
            return hit, tree
    return None, None


def find_node_exe() -> Path | None:
    """The real ``node`` executable npm lifecycle scripts and node-gyp should run, or None
    (see node_exe_source())."""
    return node_exe_source()[0]


def _node_exe_hint() -> str:
    return ("Use a wheel built from a windows_node_build release that contains node.exe "
            "(bundled as nodebridge/node.exe), point NODE_SOURCE_DIR at a Node.js tree built with "
            "`vcbuild.bat release <arch> dll` (out/Release/node.exe + libnode.dll), or set "
            "NODEBRIDGE_NODE_EXE to a node.exe that has libnode.dll beside it.")


def prepare_npm_env(args: list[str]) -> Path | None:
    """Make npm's lifecycle scripts / node-gyp use the same Node.js as nodebridge.

    1. node executable (find_node_exe()): its directory is put first on PATH and NODE /
       npm_node_execpath are set to it, so ``node`` in lifecycle scripts and npm's
       ``node-gyp.cmd`` (``@node "%npm_config_node_gyp%" %*``) run it instead of a node on
       PATH. npm itself overwrites NODE from process.execPath; run_npm() also rewrites
       process.execPath / process.argv[0] to it before npm starts. When find_node_exe()
       is None (Linux/macOS built against the system libnode) PATH / NODE are left alone.
    2. nodedir: see below.
    Returns the node executable, or None.

    Node SDK: point node-gyp (run by npm for native addons) at the Node SDK of node_dir().

    When an SDK is selected ($NODEBRIDGE_NODE_DIR or the bundled nodebridge/node/), every
    ambient npm_config_nodedir / npm_package_config_node_gyp_nodedir is removed and the SDK is
    set through the variable that matches the npm version (nodebridge.sdk.nodedir_env_names():
    npm_package_config_node_gyp_nodedir for npm >= 11, npm_config_nodedir for older npm, both if
    the version is unknown; npm >= 11 warns `Unknown env config "nodedir"` about npm_config_*).
    node-gyp applies these environment variables after parsing its command line, so an ambient
    value would otherwise win over the bundled SDK.
    Exception: if the npm command line itself contains --nodedir, the variables are only
    removed, so that explicit argument is honoured.
    Without an SDK nothing is changed.
    """
    exe = find_node_exe()
    if exe is not None:
        _prepend_path(str(exe.parent))
        os.environ["NODE"] = str(exe)
        os.environ["npm_node_execpath"] = str(exe)
    sdk = _npm_nodedir()
    if _is_win():
        # Layer 2: an old node-gyp (host-exe-only or UNICODE-broken delay-load hook, or no node.dll
        # lookup) that npm runs gets replaced by a patched copy, for builds that bypass the SDK
        # (explicit --nodedir). Builds against the SDK are covered by its overlay (Layer 1).
        _prepare_node_gyp(find_npm_cli("npm"))
    if sdk is None:
        return exe
    for key in list(os.environ):
        if _NODEDIR_ENV_RE.match(key):
            del os.environ[key]
    if not _has_nodedir_arg(args):
        from . import sdk as _sdk
        names = list(_sdk.nodedir_env_names())
        if _is_win() and _sdk.NODEDIR_ENV not in names:
            # node-gyp < 11.4 (a project's own node_modules/node-gyp) only reads npm_config_nodedir;
            # npm >= 11 prints a harmless `Unknown env config "nodedir"` warning about it.
            names.append(_sdk.NODEDIR_ENV)
        for name in names:
            os.environ[name] = sdk
    return exe


_NODE_GYP_ENV_RE = re.compile(r"^npm_config_node_gyp$", re.I)
NODE_GYP_PATCH_ENV = "NODEBRIDGE_PATCH_NODE_GYP"   # =0 disables the patched node-gyp copy


def _env_value(pattern: re.Pattern) -> str | None:
    for key, value in os.environ.items():
        if pattern.match(key) and value.strip():
            return value
    return None


def _prepare_node_gyp(npm_cli) -> Path | None:
    """Windows: point npm's `node-gyp` script command at a patched copy of npm's node-gyp when its
    delay-load hook does not resolve libnode.dll / node.dll safely. Returns the node-gyp.js used,
    or None when nothing was changed. A user-supplied npm_config_node_gyp is respected."""
    if os.environ.get(NODE_GYP_PATCH_ENV, "").strip().lower() in ("0", "false", "no", "off"):
        return None
    if _env_value(_NODE_GYP_ENV_RE) is not None:
        return None
    try:
        from . import _delay_load
        gyp_dir = _delay_load.npm_node_gyp_dir(npm_cli)
        if gyp_dir is None:
            return None
        hook = gyp_dir / "src" / "win_delay_load_hook.cc"
        kind = _delay_load.classify_hook(hook.read_text(encoding="utf-8", errors="replace")
                                         if hook.is_file() else None)
        if not _delay_load.hook_needs_patch(kind):
            return None
        patched = _delay_load.patched_node_gyp(gyp_dir)
    except Exception:  # noqa: BLE001 -- never let the fallback break npm
        return None
    if patched is None:
        return None
    for key in [k for k in os.environ if _NODE_GYP_ENV_RE.match(k)]:
        del os.environ[key]
    os.environ["npm_config_node_gyp"] = str(patched)
    return patched


# ---------------------------------------------------------------------------
# python pinning: every ``python`` started by the CLI (npm / npx lifecycle scripts, node-gyp,
# child_process in scripts run by the CLI) is the interpreter running the CLI (sys.executable).
# ---------------------------------------------------------------------------
_PY_ENV_RE = re.compile(r"^(python|npm_config_python|npm_package_config_node_gyp_python|"
                        r"node_gyp_force_python)$", re.I)
_SHIM_MARKER = "nodebridge-python.txt"


def current_python() -> str | None:
    """The interpreter that runs the CLI, as an executable path usable by child processes."""
    exe = sys.executable
    if not exe:
        return None                      # embedded interpreter without sys.executable
    p = Path(exe)
    low = p.name.lower()
    if _is_win() and (low.startswith("pythonw") or low.startswith("pyw")):
        # GUI interpreter: prefer the console one beside it, so child output is not lost
        for alt in (p.with_name("python" + p.name[len("pythonw"):]) if low.startswith("pythonw")
                    else None, p.with_name("python.exe")):
            if alt is not None and alt.is_file():
                p = alt
                break
    try:
        return str(p.resolve())
    except OSError:
        return str(p)


def _win_shim_arch() -> str:
    import sysconfig
    plat = (sysconfig.get_platform() or "").lower()
    if "arm64" in plat:
        return "arm64"
    if plat == "win32":
        return "x86"
    return "x64"


def _shim_base() -> Path:
    import tempfile
    return Path(tempfile.gettempdir()) / "nodebridge-python-shims"


def _write_if_changed(path: Path, data: bytes, mode: int | None = None) -> None:
    try:
        if path.is_file() and path.read_bytes() == data:
            return
    except OSError:
        pass
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def python_shim_dir(python: str) -> Path | None:
    """Directory with ``python`` / ``python3`` (/ ``py`` on Windows) that run *python*, or None.

    Windows: copies of the shim executables built by setup.py (nodebridge/_pyshim/, kernel32-only, same
    architecture as this Python) plus nodebridge-python.txt naming *python*. They are real .exe
    files, so they work for CreateProcess / libuv lookups (npm scripts, node-gyp's execFile,
    child_process without shell) as well as cmd.exe; the py shim drops the launcher's version
    switches (``py -3 ...``). A copy of python.exe itself would break virtual environments
    (sys.prefix would become the shim directory).
    Unix: ``#!/bin/sh`` scripts that exec *python*.
    The directory is per interpreter path and per user temp dir; files are rewritten only when
    their content changed.
    """
    import hashlib
    key = hashlib.sha256(os.path.normcase(python).encode("utf-8")).hexdigest()[:16]
    d = _shim_base() / key
    try:
        d.mkdir(parents=True, exist_ok=True)
        if _is_win():
            arch = _win_shim_arch()
            pkg = Path(__file__).resolve().parent / "_pyshim"
            for name, kind in (("python.exe", "python"), ("python3.exe", "python"), ("py.exe", "py")):
                src = pkg / f"{kind}_{arch}.exe"
                if not src.is_file() and arch == "arm64":
                    src = pkg / f"{kind}_x64.exe"      # ARM64 Windows runs x64 executables
                _write_if_changed(d / name, src.read_bytes())
        else:
            quoted = "'" + python.replace("'", "'\\''") + "'"
            script = f'#!/bin/sh\nexec {quoted} "$@"\n'.encode("utf-8")
            for name in ("python", "python3"):
                _write_if_changed(d / name, script, 0o755)
        _write_if_changed(d / _SHIM_MARKER, (python + "\n").encode("utf-8"))
    except OSError as e:
        print(f"nodebridge: warning: cannot create python shims in {d}: {e}", file=sys.stderr)
        return None
    return d


def pin_python() -> str | None:
    """Make child processes of the CLI run this interpreter when they invoke python.

    * NODE_GYP_FORCE_PYTHON and PYTHON are set to the current interpreter, and ambient
      npm_config_python / npm_package_config_node_gyp_python (any case) are removed: node-gyp
      (>= 8) tries NODE_GYP_FORCE_PYTHON first, then --python / npm config python, then PYTHON,
      before py / python3 / python on PATH.
      NODE_GYP_FORCE_PYTHON comes before --python, so an explicit `--python` is overridden too.
    * a shim directory is put first on PATH, so ``python``, ``python3`` and ``py`` resolve to the
      current interpreter even when another python comes first on PATH.
    Returns the interpreter path, or None if it cannot be determined.
    """
    python = current_python()
    if not python:
        return None
    for key in list(os.environ):
        if _PY_ENV_RE.match(key):
            del os.environ[key]
    # NODE_GYP_FORCE_PYTHON is node-gyp's first choice (before --python / npm config python and
    # PYTHON); npm itself ignores it, so npm >= 11 does not print `Unknown env config "python"`.
    os.environ["NODE_GYP_FORCE_PYTHON"] = python
    os.environ["PYTHON"] = python
    d = python_shim_dir(python)
    if d is not None:
        _prepend_path(str(d))
    return python


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    pin_python()
    if not args:
        if sys.stdin.isatty():
            print(USAGE, file=sys.stderr)
            return 2
        args = ["-"]
    first = args[0]
    if first in ("-h", "--help"):
        print(USAGE)
        return 0
    if first in ("-v", "--version"):
        import nodebridge
        print(nodebridge.node_version() if nodebridge.node_version().startswith("v")
              else "v" + nodebridge.node_version())
        return 0
    if first in ("-e", "--eval", "-p", "--print"):
        if len(args) < 2:
            print(f"nodebridge: {first} requires an argument", file=sys.stderr)
            return 9
        return _run([*args[2:]], args[1], filename="[eval]", print_result=first in ("-p", "--print"))
    if first == "-":
        return _run([*args[1:]], sys.stdin.read(), filename="[stdin]")
    if first in ("npm", "npx"):
        return run_npm(first, args[1:])
    if first == "--":
        args = args[1:]
        if not args:
            print(USAGE, file=sys.stderr)
            return 2
    elif first.startswith("-"):
        print(f"nodebridge: unsupported option {first} (try --help)", file=sys.stderr)
        return 9
    return run_file(args[0], args[1:])


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    sys.exit(code)
