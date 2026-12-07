# node_python_bridge

Bidirectional bridging between Node.js and Python, implemented in C++.

* `src/pybridge.cc` / `src/pywrapper.cc` (node-gyp, `binding.gyp`): calling **Python from Node**.
* `src/nodebridge.cc` / `src/nodewrapper.cc` (`setup.py`): calling **Node from Python** (documented here).

## Calling Node from Python

```python
from nodebridge import NodeInterpreter

a = NodeInterpreter()                 # each object = an independent isolate + context + event loop
b = NodeInterpreter()

a.run("var x = 1; let y = 2; function f(v) { return v * 2 }")
a.run("x = f(x) + y")                 # all run() calls on one interpreter share the same global namespace
print(a["x"], b.run("typeof x"))      # 4 'undefined'  -- interpreters are isolated from each other

# ES modules: static import / export, top-level await, import(), import.meta
a.run("import fs from 'node:fs'; import { join } from 'node:path'")
a.run("const m = await import('./lib/math.mjs'); m.add(1, 2)")
a.run("import pkg from 'some-npm-package'")        # resolved from node_modules in cwd
print(a.run("join('a', 'b')"))                      # imported bindings stay available in later run() calls

f = a.run("(p, q) => p + q"); f(1, 2)               # JS function -> NodeObject, callable directly
a.require("path").basename("/x/y.txt")              # CommonJS require
ns = a.import_module("./lib/math.mjs")              # dynamic import, returns the module namespace
a.run("fetchSomething()", await_result=True)        # wait for a Promise result
a.spin_event_loop()                                 # drain pending timers / I/O
a.close()                                           # or: with NodeInterpreter() as a:
```

`NodeInterpreter(cwd=None, argv=None, exec_argv=None)`: `cwd` is the directory used to resolve relative
paths and bare module names (default `os.getcwd()`).

Return values: `undefined`/`null` → `None`; boolean/number/string/BigInt → the matching Python type
(integral numbers come back as `int`); everything else (objects, arrays, functions, Promises...) →
`NodeObject`, which supports `obj.prop`, `obj["k"]`, `obj(...)`, `.to_python()` and `.wait()`. Note that
`NodeObject`'s own method names (`get`/`set`/`call`/`wait`/`keys`/`release`/`to_python`) shadow JS
properties of the same name — use `obj["get"](...)` in that case. JS exceptions become
`nodebridge.JSError` (attributes `js_name` / `js_message` / `js_stack` / `js_value`); uncaught exceptions
and unhandled rejections are raised in Python instead of terminating the process, and `process.exit()`
only stops that one interpreter.

### `python -m nodebridge`: use it like the `node` CLI

```sh
python -m nodebridge script.js arg1 arg2       # run a script (CommonJS / ESM auto-detected, require.main === module holds)
python -m nodebridge -e "console.log(1+1)"     # evaluate code
python -m nodebridge -p "process.version"      # evaluate and print the result
echo "console.log(42)" | python -m nodebridge -  # read the script from stdin
python -m nodebridge -v                        # print the Node version
python -m nodebridge npm install left-pad      # run npm (npx works too)
```

Behaviour follows `node` closely: `process.argv = [python, <absolute script path>, ...args]`; the exit
code comes from `process.exit(n)` / `process.exitCode`, and is 1 for uncaught exceptions (stack trace on
stderr); the event loop runs to completion and `beforeExit` fires. Node's `--options` are not supported
(they cause an error exit with status 9).

For `npm` / `npx`, the npm CLI shipped with the embedded Node is used; set `NODEBRIDGE_NPM_CLI` to
override its location, and note that `NODE` is set to a `node` on `PATH` while npm runs so lifecycle
scripts see a usable `process.execPath`.

### Notes and limitations

* Threads: multiple Python threads may use interpreters concurrently; calls are serialised, never run in
  parallel.
* Non-Python types: values with no Python equivalent stay as `NodeObject`; call `.to_python()` when you
  need a plain Python structure.
* Subinterpreters: the module can only be loaded in the main Python interpreter.
* ESM caveat: imported bindings are plain globals, not live bindings; importing a name previously
  declared with `let`/`const` reports a redeclaration error.

## Building

Both sides use the **Python Limited API** only, so a platform needs at most three `nodebridge` wheels,
selected by `NODEBRIDGE_ABI`:

| wheel | CPython versions |
| --- | --- |
| `cp310-abi3` | any CPython >= 3.10 (3.10/3.11 only have this one) |
| `cp312-abi3` | any CPython >= 3.12 |
| `cp315-abi3.abi3t` | free-threaded 3.15t+ and GIL 3.15+ |

Module file names: `nodebridge.pyd` on Windows; on Linux/macOS `nodebridge.abi3.so` for abi3 and
`nodebridge.abi3t.so` for abi3t. When several wheels are present, pip picks the highest abi3 tag it
supports.

| `NODEBRIDGE_ABI` | result |
| --- | --- |
| `auto` (default) | GIL: < 3.12 → `abi3-310`, >= 3.12 → `abi3-312`; free-threaded >= 3.15 → `abi3t`; 3.13t/3.14t → `none` (no Limited API) |
| `abi3` | same as `auto` for GIL builds |
| `abi3-310` | force `cp310-abi3` (buildable with any Python >= 3.10) |
| `abi3-312` | force `cp312-abi3` (requires a build Python >= 3.12) |
| `abi3t` | see below |
| `none` | build for the exact version (`cp3XY-cp3XY`) |

You need Python >= 3.10, a C++20 compiler, and **libnode** (Node as a library, not the node executable).
Run `python find_node.py` to see which library will be used.

### abi3t (PEP 803, free-threaded 3.15t+)

CPython 3.15 adds a stable ABI that also works under free-threading. With `NODEBRIDGE_ABI=abi3t` the
wheel (`cp315-abi3.abi3t`, dual-tagged) loads on 3.15t+ **and** on GIL 3.15+; set
`NODEBRIDGE_ABI3T_TAG=abi3t` for a 3.15t-only tag (`cp315-abi3t`).

```bat
py -3.15t -m pip install .                    :: auto -> cp315-abi3.abi3t
set NODEBRIDGE_ABI=abi3t& py -3.15 -m build   :: build an abi3t wheel from GIL 3.15
set NODEBRIDGE_ABI=abi3-310& py -3.14 -m build  :: build a cp310-abi3 wheel with a newer Python
```

### Windows (build the DLL flavour of Node from source)

The official installer ships only `node.exe`, so you need `libnode.dll` + `libnode.lib` to link against.
Build them yourself (about 1–2 hours), or let the build download a prebuilt package (see the environment
variables below).

```bat
git clone --branch v24.x https://github.com/nodejs/node C:\Users\<you>\node24
cd C:\Users\<you>\node24
vcbuild.bat release x64 dll          :: needs VS2022 C++ workload + ClangCL, Python, NASM

cd C:\Users\<you>\node_python_bridge
set NODE_SOURCE_DIR=C:\Users\<you>\node24     :: optional; ~/node24 and ~/node are auto-discovered
python compile.py                    :: = python setup.py build_ext --inplace
python test\test_interpreter.py -v  :: if nodebridge is already importable (e.g. an installed wheel), the tests use that copy
```

```bat
pip install .                        :: install into the current environment (link mode by default, see below)
pip install -e .                     :: editable install
```

#### `NODEBRIDGE_BUNDLE_RUNTIME` (Windows only): link libnode.dll or bundle it

`libnode.dll` is about 90 MB, so local builds link to it instead of copying it.

| value | behaviour | use case |
| --- | --- | --- |
| unset / `0` (default) | do **not** copy libnode.dll; create a file link to it and record its location for import | local development |
| `1` | copy `libnode.dll` into the wheel so it is self-contained | Windows CI, releases |

The legacy `NODEBRIDGE_BUNDLE_LIBNODE=1` is still accepted as an alias. On Linux/macOS this variable is
ignored — libnode is never bundled there.

```bat
set NODEBRIDGE_BUNDLE_RUNTIME=1
python -m build                      :: wheel that ships libnode.dll
```

#### Prebuilt Windows libnode

If `NODE_SOURCE_DIR` / `NODE_LIBRARY` are unset and no local source tree is found, `setup.py` /
`find_node.py` download a prebuilt package from
[Locked-chess-official/windows_node_build](https://github.com/Locked-chess-official/windows_node_build/releases)
(default tag **v26.14.0**). The URL pattern is:

`https://github.com/<repo>/releases/download/<tag>/libnode-win-<arch>.zip`

where `<tag>` is the Node version (with or without a leading `v`) and `<arch>` is `x64` / `arm64` / `x86`
(x86 only exists for Node <= 22 releases). Each archive has a sidecar `.sha256` file that is verified
unless `NODEBRIDGE_LIBNODE_SHA256` overrides it.

| variable | meaning |
| --- | --- |
| `NODEBRIDGE_LIBNODE_URL` | archive URL (https / file://) or local path; disables repo/tag lookup |
| `NODEBRIDGE_LIBNODE_REPO` | `owner/name`, default `Locked-chess-official/windows_node_build` |
| `NODEBRIDGE_LIBNODE_TAG` | release tag (default **v26.14.0**; `latest` picks the newest completed release) |
| `NODEBRIDGE_LIBNODE_ARCH` | `x64` / `arm64` / `x86`; auto-detected from the build environment |
| `NODEBRIDGE_LIBNODE_ASSET` | asset name, default `libnode-win-<arch>.zip` |
| `NODEBRIDGE_LIBNODE_SHA256` | override the checksum |
| `NODEBRIDGE_LIBNODE_PDB` | set to `1` to also download the PDB package |
| `NODEBRIDGE_FETCH_LIBNODE` | `1` force download, `0` disable auto-download |
| `GITHUB_TOKEN` / `GH_TOKEN` | optional auth for the GitHub API, avoids rate limits |

```bat
python tools/fetch_libnode.py --tag v26.14.0 --arch x64
python tools/fetch_libnode.py --tag v26.14.0 --arch arm64 --download-only --dest libnode-win-arm64.zip
```

### Linux / macOS (libnode comes from the system)

libnode is never bundled here; the extension links the system shared library.

* Debian/Ubuntu: `sudo apt install libnode-dev` (Debian 13 ships Node 20.19; Ubuntu 24.04 only has Node 18)
* macOS: Homebrew `node` (`brew install node`; ships `libnode.<ABI>.dylib` and headers)
* or build it yourself: `./configure --shared && make -j`, then point `NODE_SOURCE_DIR` at the source tree

Lookup order at build time: `NODE_LIBRARY`(+`NODE_INCLUDE_DIR`) → `NODE_SOURCE_DIR/out/Release` →
pkg-config → library directory scan. `python find_node.py` shows the chosen library.

```sh
sudo apt install libnode-dev
python3 compile.py
python3 test/test_interpreter.py -v
```

**Finding libnode at runtime:** if the library lives outside the standard paths, set `NODE_DLL_PATH`,
`NODE_LIBRARY`, `NODE_SOURCE_DIR`, or `LD_LIBRARY_PATH` / `DYLD_LIBRARY_PATH`. When `import nodebridge`
fails, the error message lists the required library name, the Node version/ABI it was built against, the
directories searched, and how to fix it.

**Wheel caveat:** Linux/macOS wheels depend on a system libnode with the same ABI, so a new Node major
version means rebuilding; prefer installing from sdist for redistribution.

## Calling Python from Node (`pybridge`, node-gyp)

`pybridge` uses the **Python Limited API** (stable ABI, minimum CPython 3.10), so a single
`pybridge.node` works with any CPython >= 3.10. On Windows it links against the `python3` runtime DLL,
which must be on the DLL search path. Free-threaded Python (3.15t+) is supported via abi3t
(`PYBRIDGE_ABI=abi3|abi3t`); note that a given `pybridge.node` only works with the runtime flavour it
was linked against (`python3.dll` for GIL builds, `python3t.dll` for free-threaded ones).

```bat
npm install                          :: = node-gyp rebuild
```

Runtime notes:

* On Windows with Python <= 3.10, set `PYTHONHOME` to the Python installation directory so the embedded
  interpreter can locate the standard library.
* On Linux, extension modules such as `math`, `_decimal` or `ctypes` need libpython loaded globally;
  `pybridge` takes care of this.

## Editor support: clangd (VS Code)

Run `python tools/gen_compile_commands.py` to generate `compile_commands.json` (gitignored), then install
the clangd extension in VS Code and disable the cpptools IntelliSense engine to avoid conflicts.

```
npm install                                  # provides node-addon-api, needed by pybridge
python tools/gen_compile_commands.py         # uses the current Python headers; --python-include overrides
python tools/gen_compile_commands.py --abi abi3-310   # or abi3-312 / abi3t
```

Useful flags: `--abi auto|abi3|abi3-310|abi3-312|abi3t` (defaults to `NODEBRIDGE_ABI`, else `auto`),
`--node-source`, `--node-include`, `--addon-api`, `--compiler`, `-o`. Re-run after switching Python or
Node versions. A `.clangd` file is checked in, pointing at `compile_commands.json`.

## CI (`.github/workflows/`)

| workflow | what it does |
| --- | --- |
| `libnode.yml` | Windows reusable workflow: fetches prebuilt libnode (default tag **v26.14.0**; override via `prebuilt_url` / `prebuilt_repo` / `prebuilt_tag` inputs or the `NODEBRIDGE_LIBNODE_REPO` / `_TAG` repository variables), or builds from source when `use_prebuilt: false`; uploads a trimmed tree as the `libnode-windows` artifact. |
| `tests.yml` | Tests both sides: `nodebridge` (compile + test suite + pip-install smoke test) on Windows, Linux and macOS (experimental), across Python 3.10–3.15/3.15t; `pybridge` (`npm install` + `npm test` + C-extension smoke test) on all three platforms with Python 3.10/3.14/3.15t. |
| `wheels.yml` | Builds `cp310-abi3`, `cp312-abi3` and `cp315-abi3.abi3t` wheels per platform, checks their tags/contents and smoke-tests them in a fresh venv; `resolve-windows` / `resolve-linux` verify that `pip install --no-index --find-links` picks the right wheel for each Python version. |
