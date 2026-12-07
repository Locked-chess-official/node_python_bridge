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
up in $NODEBRIDGE_NPM_CLI, the path recorded at build time, $NODE_SOURCE_DIR/deps/npm and
next to a `node`/`npm` found on PATH (see find_npm_cli()).
"""
from __future__ import annotations

import os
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
                 (npm is found via $NODEBRIDGE_NPM_CLI, $NODE_SOURCE_DIR/deps/npm or a `node` on PATH)
"""


def _runtime_info():
    try:
        from . import _node_runtime as rt
        return rt
    except ImportError:
        return None


def _is_npm_cli(p: Path, name: str) -> bool:
    return p.is_file() and p.name.startswith(name)


def find_npm_cli(tool: str = "npm") -> Path | None:
    """Locate npm-cli.js (tool='npm') or npx-cli.js (tool='npx')."""
    script = f"{tool}-cli.js"
    cands: list[Path] = []

    def add_pkg_dir(d):  # <...>/node_modules/npm  or  <...>/deps/npm
        cands.append(Path(d) / "bin" / script)

    env = os.environ.get("NODEBRIDGE_NPM_CLI")
    if env:
        p = Path(env)
        if p.is_dir():
            add_pkg_dir(p if (p / "bin").is_dir() else p / "node_modules" / "npm")
        else:
            cands.append(p.with_name(script) if p.name.startswith(("npm-cli", "npx-cli")) else p)
    rt = _runtime_info()
    rec = getattr(rt, "NPM_DIR", None) if rt else None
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


def _real_node_exe() -> str | None:
    return shutil.which("node") or shutil.which("nodejs")


def _run(argv_after_exe: list[str], code: str, *, filename: str | None = None,
         print_result: bool = False) -> int:
    import nodebridge
    from nodebridge import JSError, NodeInterpreter

    js = None
    try:
        js = NodeInterpreter(cwd=os.getcwd(), argv=argv_after_exe)
        try:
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


def run_file(path: str, args: list[str]) -> int:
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
    return _run([str(resolved), *args], "require('module').runMain()", filename="[nodebridge main]")


def run_npm(tool: str, args: list[str]) -> int:
    cli = find_npm_cli(tool)
    if cli is None:
        print(f"nodebridge: cannot find {tool}-cli.js. Set NODEBRIDGE_NPM_CLI to npm-cli.js (or the npm "
              "package directory), set NODE_SOURCE_DIR to a Node.js source tree (deps/npm), or put a Node.js "
              "installation (node + npm) on PATH.", file=sys.stderr)
        return 127
    node_exe = _real_node_exe()
    if node_exe and "NODE" not in os.environ:
        # npm hands $NODE to lifecycle scripts; process.execPath here is python.
        os.environ["NODE"] = node_exe
    return run_file(str(cli), args)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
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
