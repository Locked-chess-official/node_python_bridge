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

### Shutdown: the same exit sequence as `node.exe`

When Python exits (an `atexit` hook), when an interpreter is closed (`close()`, `with`,
`shutdown()`, `nodebridge.shutdown()`) or garbage-collected, the embedded Node does what `node.exe`
does before it exits (`node::SpinEventLoop`):

1. run the event loop until it is empty (pending timers, I/O, un-awaited promises such as a
   `zeromq` `bind()` all finish first),
2. emit `process.on('beforeExit')` -- if a handler schedules more work the loop runs again, repeatedly,
3. emit `process.on('exit')` with `process.exitCode`,
4. run the environment's cleanup hooks (native addons release their resources) and only then dispose
   the environment, isolate and loop.

```python
rc = interp.shutdown()          # same as close(), but returns the exit code node.exe would exit with
interp.exit_code, interp.timed_out
interp.close(timeout=2.0)       # per-call drain budget
nodebridge.shutdown()           # every open interpreter (this also runs automatically at Python exit)
```

* **Never hangs by default.** The drain is bounded by `NODEBRIDGE_EXIT_TIMEOUT` seconds (default `5`,
  `0` = wait forever; `timeout=` on `close()`/`shutdown()`/`nodebridge.shutdown()` overrides it). When it
  expires the environment is stopped (`node::Stop`: JS execution is terminated, the loop is woken), the
  `'exit'` event is *not* emitted, `timed_out` is `True`, the exit code is `1`, and cleanup/teardown still
  run -- so a never-ending `setInterval` cannot block Python exit.
* **Exit codes are reported, not applied.** `process.exitCode` / `process.exit(n)` (from a timer, a
  `beforeExit` handler, ...) end that interpreter only; the number is returned by `shutdown()` and kept in
  `interp.exit_code`. It never changes the Python process' own exit status and never kills Python.
* **Uncaught errors during the drain** behave like `node.exe`: the stack goes to stderr and the exit code
  is `1` (unless the program installed its own `'uncaughtException'` listener).
* The GIL is released while the loop spins for `atexit`, `close()`, `shutdown()` and `with`, so other Python
  threads (and JS -> Python callbacks) keep running; `__del__`/GC-triggered teardown keeps it. All of it
  runs under the bridge's global lock, so it is safe from several threads and on free-threaded builds.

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
override its location.

#### `node` for npm lifecycle scripts and node-gyp

npm runs package scripts through the shell, and npm's `node-gyp.cmd` is `@node ...`, so the `node`
on `PATH` is what lifecycle scripts and node-gyp start. `python -m nodebridge npm|npx` puts a real
`node` executable from the same Node.js build first on `PATH`, sets `NODE` / `npm_node_execpath`,
and makes `process.execPath` point at it. `nodebridge.node_exe()` returns the path.

* Windows: `NODEBRIDGE_NODE_EXE`, then a configured local Node.js tree (`NODE_SOURCE_DIR` /
  `NODE_DIR` → `out\Release\node.exe`), then the tree linked at build time, then the `node.exe`
  bundled in the wheel (`nodebridge\node.exe`, next to `libnode.dll`). Each one needs `libnode.dll`
  beside it. If there is none, `npm` / `npx` stop with an error. Wheels contain `node.exe` only
  when built from a libnode release that has it.
* Linux/macOS: if nodebridge was built against a custom Node.js source tree, that tree's
  `out/Release/node` is used in the same way. If it was built against the system libnode
  (distro package, Homebrew), `node`, `PATH` and `NODE` are left alone.

Windows wheels also bundle a small Node.js SDK in `nodebridge/node/`: the Node headers
(`include/node/`), the import library (`Release/node.lib`) and npm/npx (`node_modules/npm/`).
`python -m nodebridge npm install <pkg>` uses the bundled npm, and native addons are built by
node-gyp against the bundled headers. Helpers: `nodebridge.node_dir()`, `nodebridge.include_dir()`, `nodebridge.npm_path()`.

`node_dir()` / `include_dir()` (and the nodedir environment variable, which `python -m nodebridge npm|npx`
sets for node-gyp; see below for which variable) follow the `node.exe` of `node_exe()`, so headers and executable come from the same
Node.js:

1. `NODEBRIDGE_NODE_DIR` (explicit override): an SDK directory with `include/node/node.h`, or a
   Node.js source tree.
2. The custom Node.js source tree that `node_exe()` comes from: `NODE_SOURCE_DIR` / `NODE_DIR`, the
   tree containing `NODEBRIDGE_NODE_EXE` (`<tree>\out\Release\node.exe`), or the custom tree linked
   at build time. node-gyp cannot use a source tree as `--nodedir` on Windows directly (it links
   `<nodedir>\Release\node.lib`, and the tree's `out\Release\node.lib` is the import library of
   `node.exe`), so nodebridge generates a small SDK in the node-gyp layout in a cache directory
   (`%LOCALAPPDATA%\nodebridge\node-sdk\`, `$XDG_CACHE_HOME/nodebridge/node-sdk/`, override
   `NODEBRIDGE_SDK_CACHE`): `include/node/` (hard links to the tree's headers) and
   `Release/node.lib` (hard link to the tree's `out\Release\libnode.lib`). The tree is not modified.
3. The SDK bundled in the wheel (`nodebridge/node/`), also used when `node.exe` is the bundled one
   (including executables from the fetched `build/libnode-prebuilt` tree).

On Linux/macOS, builds against the system libnode never use step 2. A `--nodedir` on the npm command
line is honoured. The npm CLI itself is still chosen by `NODEBRIDGE_NPM_CLI`, `NODEBRIDGE_NODE_DIR`,
then the bundled npm.

### Threads and parallelism

nodebridge uses the model Node.js itself uses for `worker_threads`: every worker has its own V8
isolate, `node::Environment` and libuv loop and runs it on one thread at a time (holding a
`v8::Locker`); only per-process initialisation and the `MultiIsolatePlatform` (thread-safe,
per-isolate task queues) are shared, and threads never touch another isolate's handles.

* **One `NodeInterpreter` = one isolate = the unit of concurrency.** Each interpreter has its own lock.
  Calls on *different* interpreters from different Python threads run truly in parallel; calls on the
  *same* interpreter are serialised (a V8 isolate is single-threaded, like one Node.js thread), so a
  shared interpreter is safe to use from many threads. There is no process-wide bridge lock.
* While JavaScript runs (`run()`, calling JS functions, `wait()`, `spin_event_loop()`, the shutdown
  drain, creating and disposing an interpreter), the calling thread detaches from Python (releases the
  GIL), so other Python threads keep running and other interpreters' JS overlaps on GIL builds too. On
  free-threaded builds (3.13t+) the module keeps the GIL disabled and never blocks a stop-the-world GC.
* A thread waiting for a busy interpreter waits detached from Python, so there are no GIL/lock
  deadlocks. Garbage collection of `NodeObject`s never blocks: if their interpreter is busy, the V8
  handles are queued and released by the next call on it.
* For CPU-bound parallel JS, create one interpreter per thread (or per subinterpreter).

### Notes and limitations

* Threads: see [Threads and parallelism](#threads-and-parallelism). Different `NodeInterpreter`s run
  JavaScript in parallel; calls on one interpreter are serialised.
* Non-Python types: values with no Python equivalent stay as `NodeObject`; call `.to_python()` when you
  need a plain Python structure.
* Subinterpreters: supported, including subinterpreters with their own GIL (`concurrent.interpreters`,
  Python 3.14+). Each Python interpreter has its own module state, types, `JSError` and atexit hook;
  `nodebridge.shutdown()` and the atexit hook only close the `NodeInterpreter`s created in that Python
  interpreter. `NodeInterpreter` / `NodeObject` objects cannot be shared between Python interpreters.
  `pybridge` loaded inside a `NodeInterpreter` calls back into the Python interpreter that created it
  (see [Inside nodebridge](#inside-nodebridge-callbacks-go-to-the-owning-python-interpreter)).
* ESM caveat: imported bindings are plain globals, not live bindings; importing a name previously
  declared with `let`/`const` reports a redeclaration error.

## Building

The `nodebridge` extension is built against the **full CPython API** (not the Stable ABI). Wheels are
version-specific: `cp310`, `cp311`, … including free-threaded tags such as `cp313t` and `cp314t`.
The Node→Python addon (`pybridge`) is separate and still uses the Limited API (see below).

You need Python >= 3.10, a C++20 compiler, and **libnode** (Node as a library, not the node executable).
Run `python find_node.py` to see which library will be used.

```bat
py -3.14 -m pip install .
py -3.14t -m pip install .                 :: free-threaded 3.14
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
python -m build                      :: wheel that ships libnode.dll (+ nodebridge/node: headers, node.lib, npm)
```

Set `NODEBRIDGE_BUNDLE_NODE_SDK=0` to bundle libnode.dll without the `nodebridge/node/` SDK (in link mode
it skips the SDK generated from the source tree, see the section on native addons below).

##### VC runtime (Windows bundled builds)

With `NODEBRIDGE_BUNDLE_RUNTIME=1`, the build also copies the Visual C++ runtime DLLs that the bundled
binaries import — the closure of `msvcp140*` / `vcruntime140*` imports of `libnode.dll`, the
`nodebridge` extension and `node.exe` (plus the VC runtime DLLs they import themselves) — into
`nodebridge/`, **under mangled names** (`msvcp140-<hash>.dll`, the same content-hash scheme as
delvewheel). The import tables of `libnode.dll`, the extension, `node.exe` and the copied VC runtime
DLLs are rewritten to the mangled names with delvewheel's `delvewheel._dll_utils.replace_needed`
(delvewheel 1.x, a build requirement on Windows). `libnode.dll` itself keeps its name, so third-party
native addons still import it by name.

Because the file names are unique, Windows can never satisfy these imports with another
`msvcp140.dll` (an old copy first on `PATH`, e.g. from a JDK, or one shipped by another package), and
delvewheel in CI no longer vendors anything. The VC runtime DLLs are taken from the MSVC
redistributable only, never from `PATH`:

| variable | meaning |
| --- | --- |
| `NODEBRIDGE_VCRUNTIME_DIR` | CRT directory (`...\<arch>\Microsoft.VC14x.CRT`) or a parent of it; error if it has no CRT for the target architecture |
| `VCToolsRedistDir` | set by the VS developer prompt; `<arch>\Microsoft.VC14x.CRT` is used |
| (vswhere) | otherwise the newest `VC\Redist\MSVC\<ver>\<arch>\Microsoft.VC14x.CRT` of any installed Visual Studio |
| `NODEBRIDGE_BUNDLE_VCRUNTIME=0` | do not bundle the VC runtime (the binaries keep their plain `msvcp140.dll` imports) |

Without `NODEBRIDGE_BUNDLE_VCRUNTIME=0`, a bundled build fails if no redistributable is found. The
target architecture is the same as for the prebuilt libnode (`NODEBRIDGE_LIBNODE_ARCH`, ...).
The mangled file names are recorded as `VCRUNTIME_DLLS` in `_node_runtime.py` (names only, no paths).

##### node.dll: forwarder for cmake-js addons (Windows)

Native addons built with **cmake-js** / cmake-ts (e.g. `zeromq`) delay-load their N-API / libuv / V8
symbols from `node.exe`. Their delay-load hook first calls `GetModuleHandle("node.dll")` /
`("nw.dll")` and only then falls back to the host executable, which is `python.exe` here and exports
nothing, so the process dies on the first call. (Which addons work under `python.exe`, and how to fix
the ones that do not, is described in the next section.) nodebridge therefore ships a tiny **forwarder
`node.dll`**: no code, no imports, no CRT,
every export of `libnode.dll` forwarded to `libnode.<same name>`.

**`nodebridge.pyd` is linked against `node.dll`** (not `libnode.dll`): the loader brings `node.dll` in
together with the extension and, through the forwarders, the one `libnode.dll` (no second Node.js, no
run-time `LoadLibrary` call). `dumpbin /dependents nodebridge*.pyd` lists `node.dll`, not `libnode.dll`;
`LINKS_NODE_DLL` in `_node_runtime.py` records it.

Both files are generated at build time from the `libnode.dll` that is actually bundled / linked (so the
export set always matches), **before the extension is linked**, by `tools/node_dll.py`: libnode's export
table -> `node.def` (`name = libnode.name [DATA]`, the layout of Node's own `node.def`) -> `cl /c empty.c`
-> `lib /DEF:libnode.def` (the import library link.exe needs to accept forwarders) ->
`link /DLL /NOENTRY /NODEFAULTLIB /MACHINE:<arch> /DEF:node.def /IMPLIB:node_fwd.lib /BREPRO /RELEASE`.
`node_fwd.lib` (in `build/node-dll/`) is the import library of `node.dll` the extension links instead of
`libnode.lib`. `node.dll` is validated (machine type, export names, every export is a forwarder to
`libnode.<name>`, no imports).

* **Bundled builds** (`NODEBRIDGE_BUNDLE_RUNTIME=1`): `nodebridge/node.dll` next to `libnode.dll` (never
  touched by the VC-runtime mangling: it imports nothing). The build **fails** with the reason if the MSVC
  tools for the target architecture are missing, unless `NODEBRIDGE_BUNDLE_NODE_DLL=0`.
* **Link / dev builds** against a Node.js tree (`NODE_SOURCE_DIR` / `NODE_DIR`, or the tree found at build
  time): written next to that tree's `libnode.dll` (`<tree>\out\Release\node.dll`) only when it is
  missing or its export set differs from `libnode.dll` (export tables compared), recorded as `NODE_DLL`;
  in-place builds also link it into `src/nodebridge/` like `libnode.dll`, other link builds register the
  tree's directory with `os.add_dll_directory()` at import time.
* **Fallback**: if `node.dll` cannot be generated (no MSVC tools in a link build, or
  `NODEBRIDGE_BUNDLE_NODE_DLL=0`), the extension links `libnode.lib` as before and, only then, nodebridge
  preloads a `node.dll` of the linked tree (if one exists and matches) before any JavaScript runs. With
  `NODEBRIDGE_BUNDLE_NODE_DLL=0` there is no `node.dll`, so cmake-js addons do not load in-process.
* Standalone `node.exe` does not need it; `check_wheel.py --require-node-dll` verifies wheels (including
  that the extension imports `node.dll`).

The target-architecture tools are resolved without relying on `PATH` (a `link.exe` on PATH may be
Git's coreutils one): an already loaded vcvars environment of the same target, else `vswhere` +
`vcvarsall.bat <x64 | x64_x86 | x64_arm64 | arm64 ...>`, else
`VC\Tools\MSVC\<ver>\bin\Host<host>\<target>\link.exe`. Overrides: `NODEBRIDGE_VCVARSALL`,
`NODEBRIDGE_VCVARS_ARCH`, `NODEBRIDGE_NODE_DLL_LINK` (+ `_CL`). Diagnostics:
`python tools/node_dll.py resolve --arch x64` and `... check --arch x86`.

##### Native addons under `python.exe`: Node symbols and delay-load hooks (Windows)

A native Node addon does not contain Node.js. On Windows the linker records the DLL *name* that its
Node symbols (N-API, libuv, V8) are imported from, and a **delay-load hook** can redirect that name at
run time to a module that is already loaded. When the host is `python.exe` instead of `node.exe`,
whether an addon works depends on two things: the name in its import table, and which module its hook
looks for.

* **node-gyp** addons link `<nodedir>\$(Configuration)\node.lib` (or the downloaded `<arch>\node.lib`)
  and delay-load `node.exe` (`addon.gypi`: `DelayLoadDLLs` = `node.exe`, plus `win_delay_load_hook.cc`).
  cmake-js also delay-loads `NODE.EXE`.
  * **Recent node-gyp (>= 11.2.0**; the `libnode.dll` lookup was added in 11.1.0, which did not compile
    when `UNICODE` was defined, fixed in 11.2.0): the hook tries `GetModuleHandle("libnode.dll")` first,
    then `GetModuleHandle(NULL)`. Under `python.exe` + nodebridge `libnode.dll` is already loaded, so
    these addons **work**.
  * **Old node-gyp** (e.g. 8.4.1 / 9.4.1, still pulled in by some global tools): the hook only calls
    `GetModuleHandle(NULL)`. It works under a shared-build `node.exe` (its exports are forwarders to
    `libnode.dll`) but **fails under `python.exe`** (symbols are resolved against `python.exe`:
    missing procedure / crash). The forwarder `node.dll` does **not** help here: the addon asks for
    `node.exe`, and nothing asks for `node.dll`.
  * **Hook disabled** (`'win_delay_load_hook': 'false'` in the addon's `binding.gyp`): `node.exe` is a
    normal (hard) import, so the addon cannot even be loaded in `python.exe`.
* **cmake-js** addons (e.g. `zeromq`) delay-load `node.exe`, but the hook first looks up
  `GetModuleHandle("node.dll")` / `("nw.dll")`. The forwarder `node.dll` above covers this case.
* **Hard import of `libnode.dll`**: works directly in both hosts.

| import name (`dumpbin /imports`) | delay-load hook looks up | shared `node.exe` | `python.exe` + nodebridge | fix |
| --- | --- | --- | --- | --- |
| `node.exe`, delay-loaded | recent node-gyp (>= 11.2.0): `libnode.dll`, then host exe | works | works | none |
| `node.exe`, delay-loaded | old node-gyp: host exe only | works | **fails** | rebuild with a recent node-gyp (below) |
| `node.exe`, hard import | none (hook disabled) | works | **fails** (cannot load) | re-enable the hook, or link `libnode.lib` |
| `node.exe`, delay-loaded | cmake-js: `node.dll` / `nw.dll`, then host exe | works | works if `node.dll` is loaded | nodebridge's forwarder `node.dll` (previous section) |
| `libnode.dll`, hard import | none | works | works | none |

**Local source trees.** With `--nodedir=C:\Users\<you>\node24`, `<nodedir>\Release` is a junction to
`out\Release`, whose `node.lib` is the import library of `node.exe`, so the addon imports `node.exe` and
relies on the delay-load hook above. nodebridge avoids that: see the next section. `node_fwd.lib` is
only used by nodebridge's `setup.py`; node-gyp and cmake-js never look for it.

**Recommended: build every addon against nodebridge's SDK (nodedir environment variable).** node-gyp links
`<nodedir>\$(Configuration)\node.lib` and nothing else. nodebridge ships a node-gyp SDK directory in
the package, `nodebridge/node/`, with the same layout in both build modes:

| path in `nodebridge/node/` | wheel with a prebuilt libnode (`NODEBRIDGE_BUNDLE_RUNTIME=1`) | build against a local source tree (default) |
| --- | --- | --- |
| `include/node/**` | headers of the fetched release | headers of **that tree**, produced by its own `tools/install.py install --headers-only` (a hand-made copy plus a warning only if that script is unusable); downloaded headers are never used |
| `Release/node.lib` | copy of `libnode.lib` | **copy** (not a link) of `<tree>\out\Release\libnode.lib` |
| `Debug/node.lib` | - | copy of `<tree>\out\Debug\libnode.lib`, if that build exists |
| `node_modules/npm/**` | npm | - (npm is taken from `<tree>\deps\npm`) |

`Release\node.lib` is always the import library of **`libnode.dll`**; the tree's own
`out\Release\node.lib` (import library of `node.exe`) is never used. `setup.py` checks the copy and
fails the build if it does not target `libnode.dll` (`NODEBRIDGE_SDK_VALIDATE=0` turns that error into
a warning; `NODEBRIDGE_BUNDLE_NODE_SDK=0` skips the SDK). It is regenerated only when `libnode.lib`,
`node_version.h`, `config.gypi` or `common.gypi` of the tree changed (SHA-256), and `_node_runtime.py`
records `SDK_DIR`, `SDK_SOURCE` (`tree` / `download`), `SDK_NODE_LIB_SHA256`, `SDK_TREE` and
`SDK_TREE_LIBNODE_LIB`. Because the SDK is a copy, rebuilding Node.js later leaves it stale until
nodebridge is rebuilt / reinstalled; `python -m nodebridge.sdk --check` reports that.

Point node-gyp at it, once per shell (or in the project's `.npmrc`: `nodedir=<printed path>`):

```powershell
python -m nodebridge.sdk --env --shell powershell | Invoke-Expression    # sets the nodedir variable
npm rebuild <pkg>                                                         # or: npm install, node-gyp rebuild
```
```bat
for /f "delims=" %i in ('python -m nodebridge.sdk --env --shell cmd') do %i
```
```bash
eval "$(python -m nodebridge.sdk --env --shell bash)"
```

| command | output |
| --- | --- |
| `python -m nodebridge.sdk --print-nodedir` | absolute SDK directory |
| `python -m nodebridge.sdk --env [--shell powershell\|cmd\|bash] [--npm-version X.Y.Z]` | the nodedir variable(s) `=<dir>`, or the set-command of that shell |
| `python -m nodebridge.sdk` | SDK location, detected npm version and the variable that is used |
| `python -m nodebridge.sdk --check` | verifies headers (+ `common.gypi` / `config.gypi`), `Release\node.lib` -> `libnode.dll` and staleness; exit code 1 on problems |

From Python: `nodebridge.sdk.get_nodedir()` (warns when the SDK is stale) and
`nodebridge.sdk.npm_env(nodedir=None, npm_version=None)` (a dict to merge into the environment of
`subprocess` calls). `python -m nodebridge npm ...` already sets the same variable for you.

**Which variable.** node-gyp reads `npm_config_nodedir` *and* `npm_package_config_node_gyp_nodedir` (the
latter wins). The `npm_config_` prefix was deprecated in npm 11, and npm >= 11 prints
`npm warn Unknown env config "nodedir". This will stop working in the next major version of npm.`;
node-gyp versions bundled with npm < 11 only read `npm_config_`. nodebridge therefore picks the variable
from the npm version:

| npm version | variable |
| --- | --- |
| >= 11 | `npm_package_config_node_gyp_nodedir` |
| < 11 | `npm_config_nodedir` |
| unknown / not detectable | both |

The npm version is detected in this order: `--npm-version X.Y.Z` (CLI) or `npm_env(npm_version=...)` (API),
`$NODEBRIDGE_NPM_VERSION`, the npm that nodebridge itself runs (`python -m nodebridge npm`: the bundled SDK
npm, else the recorded / source-tree npm, its `package.json` version), then `npm` on PATH (`npm -v`). The
automatic result is cached for the process. `python -m nodebridge.sdk` shows the detected version, where it
came from and the variable used.

Addons compiled this way import `libnode.dll` directly, so they load in a shared-build `node.exe` and in
`python.exe`, whatever node-gyp version compiled them and whether the delay-load hook is enabled.
Verify with `dumpbin /imports foo.node`: it lists `libnode.dll` (not `node.exe`).

Limits (the nodedir variable is only read by node-gyp):

* **Prebuilt binaries** (prebuild / prebuildify / node-pre-gyp) are not compiled at all: set
  `npm_config_build_from_source=true` (see below) so that they are built from source against the SDK.
* **cmake-js and napi-rs** builds ignore `nodedir`; they keep working through the forwarder `node.dll`
  (previous section).
* **Packages that hardcode a lib path** in `binding.gyp` (their own `node.lib` / `libraries` entries) are
  not redirected and must be fixed in the package or patched locally.

**Fixes**

* **Rebuild with a recent node-gyp.** Check which node-gyp a project resolves, then rebuild:
  ```bat
  npm ls node-gyp
  npm rebuild <pkg>
  ```
  npm runs its bundled node-gyp (12.2.0 in npm 11.12.0 here). A package can still pull in an old copy
  as a dependency; force a recent one with npm `overrides` in the project's `package.json`:
  ```json
  { "overrides": { "node-gyp": "^12" } }
  ```
  or point npm at a recent node-gyp (`npm_config_node_gyp` is passed to lifecycle scripts):
  ```bat
  set npm_config_node_gyp=<path to a recent node-gyp>\bin\node-gyp.js
  npm rebuild <pkg>
  ```
* **Prebuilt binaries** (prebuild / prebuildify / node-pre-gyp) may have been built with an old hook.
  Force a source build with a recent node-gyp, or ask upstream to rebuild. `--build-from-source` is a
  node-pre-gyp option, not an npm option: npm 11 only warns
  (`Unknown cli config "--build-from-source"`) and forwards it to install scripts as
  `npm_config_build_from_source`, which only node-pre-gyp reads. Use the environment variable:
  ```bat
  set npm_config_build_from_source=true
  npm rebuild <pkg>
  ```
  Addons that simply compile from source (plain node-gyp install script) are rebuilt by
  `npm rebuild <pkg>` without it.
* **Hook disabled in `binding.gyp`:** remove the `'win_delay_load_hook': 'false'` override (node-gyp's
  `addon.gypi` sets it to `'true'` by default) and rebuild; or link the addon against `libnode.lib`, so
  that its import name is `libnode.dll`.

**Diagnostics** (run `dumpbin` from a VS developer prompt):

```bat
dumpbin /imports foo.node
```

`Section contains the following imports:` lists hard imports; `Section contains the following delay load
imports:` lists delay-loaded ones. The DLL names there (`node.exe`, `node.dll`, `libnode.dll`) are the
"import name" column above. `dumpbin /dependents foo.node` gives the same list in short form.

To tell the new node-gyp hook from the old one, look for the string `libnode.dll` in the binary:

```powershell
Select-String -Path foo.node -Pattern libnode.dll -Encoding ascii
```
```bat
findstr /m libnode.dll foo.node
```

A match in an addon whose delay-load section names `node.exe` means the new hook
(`GetModuleHandle("libnode.dll")`) is present. Caveat: an addon that hard-imports `libnode.dll` also
contains the string, so always read it together with `dumpbin /imports`.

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
| `NODEBRIDGE_LIBNODE_TAG` | release tag (default **v26.14.0**, **v22.23.5** for x86; `latest` picks the newest completed release) |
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

Proxies for Python objects have `.call(...)`, `.callAsync(...)` (runs the call on a libuv threadpool
thread and returns a promise), `.get(attr)`, `.set(attr, value)` and `.release()`. `runPython(code)`
runs `code` in a fresh module-like namespace and returns its top-level names; Python exceptions become
JS `Error`s carrying the Python exception text.

### Inside nodebridge: callbacks go to the owning Python interpreter

When `pybridge` is `require`d inside a `NodeInterpreter`, it does not initialize or finalize Python and
does not use `PyGILState_Ensure`. nodebridge publishes an owner record on the environment
(`include/nodebridge_owner.h`, under `Symbol.for('nodebridge.owner')`; `pybridge.ownedByNodebridge`
is `true`), and every JS -> Python call attaches through it:

* on the thread running the environment it re-attaches the thread state nodebridge saved when it
  released the GIL to run JS (or uses it directly if it is still attached), so callbacks run in the
  right (sub)interpreter and may re-enter nodebridge;
* on other threads (`callAsync`) it attaches a temporary thread state of the owning interpreter
  (`PyThreadState_EnsureFromView`, PEP 788, on 3.15+);
* when that interpreter exits, nodebridge's atexit hook marks it closed, waits (with the GIL
  released) for callbacks still running on other threads, then releases every Python object
  `pybridge` holds for it. Later calls, including through proxies created earlier, throw a JS
  `Error` ("the Python interpreter that owns this Node.js environment has been finalized").

The symbol's value is only a lookup key: `pybridge` hands it to `nodebridge_owner_acquire()` (exported
by the nodebridge extension module), which only returns live, registered records and keeps them alive
while in use. When nodebridge is loaded, `require()` of `pybridge` throws in an environment without a
valid record. That includes `worker_threads` workers: a worker can adopt its parent's record by defining
`globalThis[Symbol.for('nodebridge.owner')]` with the parent's value before it requires `pybridge`.

In a plain `node` process `pybridge` embeds Python itself (`ownedByNodebridge` is `false`) and ignores
the symbol.

## Editor support: clangd (VS Code)

Run `python tools/gen_compile_commands.py` to generate `compile_commands.json` (gitignored), then install
the clangd extension in VS Code and disable the cpptools IntelliSense engine to avoid conflicts.

```
npm install                                  # provides node-addon-api, needed by pybridge
python tools/gen_compile_commands.py         # uses the current Python headers; --python-include overrides
python tools/gen_compile_commands.py --abi abi3-310   # pybridge Limited-API flavour only
```

Useful flags: `--abi auto|abi3|abi3-310|abi3-312|abi3t` (applies to pybridge; defaults to `PYBRIDGE_ABI`
or `auto`), `--node-source`, `--node-include`, `--addon-api`, `--compiler`, `-o`. Re-run after switching
Python or Node versions. A `.clangd` file is checked in, pointing at `compile_commands.json`.

## CI (`.github/workflows/`)

| workflow | what it does |
| --- | --- |
| `libnode.yml` | Windows reusable workflow: fetches prebuilt libnode (default tag **v26.14.0**; override via `prebuilt_url` / `prebuilt_repo` / `prebuilt_tag` inputs or the `NODEBRIDGE_LIBNODE_REPO` / `_TAG` repository variables), or builds from source when `use_prebuilt: false`; uploads a trimmed tree as the `libnode-windows` artifact. |
| `tests.yml` | Tests both sides: `nodebridge` (compile + test suite + pip-install smoke test) on Windows, Linux and macOS (experimental), across Python 3.10–3.15 including free-threaded 3.13t/3.14t/3.15t; `pybridge` (`npm install` + `npm test` + C-extension smoke test) on all three platforms with Python 3.10/3.14/3.15t. |
| `wheels.yml` | Builds Windows wheels only (no sdist), one version-specific wheel per CPython (`cp310`–`cp314`, `cp313t`, `cp314t`, and 3.15/3.15t where the runner supports it) for each architecture: win_amd64, win32 (Node v22.23.5) and win_arm64 (CPython >= 3.11). The wheels bundle libnode.dll, a generated forwarder node.dll, the Node SDK (headers, node.lib, npm) and, when the libnode release has it, node.exe. The VC runtime is bundled and mangled at build time, so the delvewheel repair step runs with `--ignore-existing --no-mangle-all` (nothing to vendor; `libnode.dll` unchanged). |
| `sdist.yml` | Builds the source distribution (`nodebridge-*.tar.gz`) once on Linux and uploads it as the `sdist` artifact. Linux/macOS always install from source (no unix wheels), so the sdist is published alongside the Windows wheels. |
| `pypi.yml` | Runs when a GitHub Release is published: builds all Windows wheels via `wheels.yml` and the sdist via `sdist.yml`, then uploads them all to PyPI using trusted publishing. |
