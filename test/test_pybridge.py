"""JS -> Python callbacks through the pybridge addon (build/Release/pybridge.node) in Node.js
environments created by nodebridge: they must land in the Python interpreter that owns the
environment (also on other threads) and fail cleanly once that interpreter is finalized. Plus pybridge in a plain node process (no nodebridge).

Build the addon first: python -m nodebridge npm run install

    python test/test_pybridge.py -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import sysconfig
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import load_nodebridge  # noqa: E402
load_nodebridge.ensure_import()

import nodebridge  # noqa: E402


PYBRIDGE = HERE.parent / "build" / "Release" / "pybridge.node"
FREE_THREADED = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
CLOSED_MESSAGE = "the Python interpreter that owns this Node.js environment has been finalized"

PRELUDE = (f"import sys\nsys.path.insert(0, {str(load_nodebridge.package_root())!r})\n"
           "import nodebridge\n")

# Python module run by pybridge's runPython inside the environment.
PY_MODULE = textwrap.dedent("""
    import threading
    import sys

    def who(x=0):
        try:
            from concurrent import interpreters
            iid = interpreters.get_current().id
        except ImportError:
            iid = None
        return [iid, threading.get_ident(), x * 2]

    def reenter():
        # JS -> Python -> JS on the environment's own thread (nested attach/detach).
        return sys.modules["__main__"].js.run("40 + 2")
""")

SETUP_JS = ("const pb = require(PB); globalThis.pb = pb;"
            " globalThis.ex = pb.runPython(PYCODE); pb.ownedByNodebridge")


def skip_reason() -> str | None:
    if not PYBRIDGE.is_file():
        return f"{PYBRIDGE} not built (python -m nodebridge npm run install)"
    if FREE_THREADED:
        return "pybridge.node is built for the GIL-enabled stable ABI (abi3)"
    return None


@unittest.skipIf(skip_reason(), skip_reason() or "")
class MainInterpreterTests(unittest.TestCase):
    def setUp(self):
        self.js = nodebridge.NodeInterpreter()
        self.addCleanup(self.js.close)
        self.js.set("PB", str(PYBRIDGE))
        self.js.set("PYCODE", PY_MODULE)
        self.assertIs(self.js.run(SETUP_JS), True)

    def test_sync_callback_runs_on_the_environment_thread(self):
        _, ident, v = self.js.run("ex.who.call(21)").to_python()
        self.assertEqual(ident, threading.get_ident())
        self.assertEqual(v, 42)

    def test_async_callback_runs_on_another_thread(self):
        _, ident, v = self.js.run("ex.who.callAsync(5)", await_result=True).to_python()
        self.assertNotEqual(ident, threading.get_ident())
        self.assertEqual(v, 10)

    def test_many_async_callbacks(self):
        r = self.js.run("Promise.all(Array.from({length: 16}, (_, i) => ex.who.callAsync(i)))"
                        ".then(a => a.map(x => x[2]))", await_result=True).to_python()
        self.assertEqual(r, [2 * i for i in range(16)])

    def test_reentry_python_to_js_inside_a_callback(self):
        main = sys.modules["__main__"]
        old = getattr(main, "js", None)
        main.js = self.js
        try:
            self.assertEqual(self.js.run("ex.reenter.call()"), 42)
        finally:
            if old is None:
                del main.js
            else:
                main.js = old

    def test_python_exception_becomes_a_js_error(self):
        with self.assertRaises(nodebridge.JSError) as cm:
            self.js.run("ex.who.call(1, 2, 3)")
        self.assertIn("TypeError", str(cm.exception))
        with self.assertRaises(nodebridge.JSError) as cm:
            self.js.run("ex.who.callAsync(1, 2, 3)", await_result=True)
        self.assertIn("TypeError", str(cm.exception))

    def test_owner_record_is_read_only(self):
        r = self.js.run("const k = Symbol.for('nodebridge.owner');"
                        " const d = Object.getOwnPropertyDescriptor(globalThis, k);"
                        " [typeof d.value, d.writable, d.configurable, d.enumerable]").to_python()
        self.assertEqual(r, ["bigint", False, False, False])


@unittest.skipIf(skip_reason(), skip_reason() or "")
class PlainNodeTests(unittest.TestCase):
    """pybridge loaded by node.exe itself: embeds Python, PyGILState-based attach."""

    def test_sync_and_async_callbacks(self):
        node = nodebridge.node_exe()
        if not node or not os.path.isfile(node):
            self.skipTest("no node executable")
        script = textwrap.dedent("""
            const pb = require(process.env.PB);
            const ex = pb.runPython(process.env.PYCODE);
            const a = ex.who.call(1);
            ex.who.callAsync(2).then(b => {
              console.log(JSON.stringify({owned: pb.ownedByNodebridge, a, b}));
            }, e => { console.error(e); process.exitCode = 3; });
        """)
        env = dict(os.environ, PB=str(PYBRIDGE), PYCODE=PY_MODULE,
                   PYTHONHOME=sys.base_prefix,
                   PATH=sys.base_prefix + os.pathsep + os.environ.get("PATH", ""))
        env.pop("PYTHONPATH", None)
        p = subprocess.run([node, "-e", script], env=env, capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        r = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertIs(r["owned"], False)
        self.assertEqual(r["a"][2], 2)
        self.assertEqual(r["b"][2], 4)
        self.assertNotEqual(r["a"][1], r["b"][1])   # callAsync ran on a threadpool thread


# ---------------------------------------------------------------------------
# Teardown while a callAsync is in flight (must not deadlock)
# ---------------------------------------------------------------------------
# Runs in a child process so that a deadlock fails the test (timeout) instead of hanging the
# suite. The Python function sleeps, then needs the GIL again to finish: a teardown that waits
# for the in-flight call while still holding Python (GIL / attached thread state) deadlocks.
INFLIGHT_BODY = textwrap.dedent("""
    import gc, sys, threading
    sys.path.insert(0, SRC)
    import nodebridge

    PYCODE = '''
    import time

    def slow(path):
        time.sleep(0.4)
        with open(path, "w") as f:
            f.write("python-done")
        return 7
    '''

    js = nodebridge.NodeInterpreter()
    js.set("PB", PB); js.set("PYCODE", PYCODE); js.set("MARK", MARK); js.set("MARK2", MARK2)
    js.run("const pb = require(PB); globalThis.ex = pb.runPython(PYCODE);"
           " ex.slow.callAsync(MARK).then(v => require('fs').writeFileSync(MARK2, 'js-' + v))")

    if ACTION == "dealloc":                 # last reference dropped on this thread
        del js
        gc.collect()
    elif ACTION == "gc_other_thread":       # collected by a cycle collection on another thread
        class Holder:
            pass
        h = Holder()
        h.js = js
        h.me = h
        del js, h
        t = threading.Thread(target=gc.collect)
        t.start()
        t.join()
    elif ACTION == "shutdown":
        js.shutdown()
    elif ACTION == "close":
        js.close()
    # "atexit": nothing, the exit hook (interpreter finalization) drains the environment
    print("teardown-returned", flush=True)
""")


@unittest.skipIf(skip_reason(), skip_reason() or "")
class TeardownWithInflightCallAsyncTests(unittest.TestCase):
    ACTIONS = ("dealloc", "gc_other_thread", "shutdown", "close", "atexit")

    def run_child(self, action: str):
        with tempfile.TemporaryDirectory() as tmp:
            mark, mark2 = os.path.join(tmp, "py.txt"), os.path.join(tmp, "js.txt")
            src = str(load_nodebridge.package_root())
            values = dict(SRC=src, PB=str(PYBRIDGE), MARK=mark, MARK2=mark2, ACTION=action)
            runner = "globals().update(VALUES)\nexec(BODY)\n"
            code = f"VALUES = {values!r}\nBODY = {INFLIGHT_BODY!r}\n{runner}"
            env = dict(os.environ)
            env.pop("PYTHONPATH", None)
            try:
                p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                                   text=True, timeout=60)
            except subprocess.TimeoutExpired as e:
                self.fail(f"deadlock: {action} with an in-flight "
                          f"callAsync did not finish in 60 s\n{e.stdout}\n{e.stderr}")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("teardown-returned", p.stdout)
            # the environment was drained like node.exe does: the call ran to completion
            # and its JS continuation ran too
            self.assertEqual(Path(mark).read_text(), "python-done")
            self.assertEqual(Path(mark2).read_text(), "js-7")

    def test_main_interpreter(self):
        for action in self.ACTIONS:
            with self.subTest(action=action):
                self.run_child(action)


# ---------------------------------------------------------------------------
# Owner-record trust, interpreter close vs. in-flight callbacks, release of held objects
# ---------------------------------------------------------------------------
def run_python_child(test: unittest.TestCase, code: str, timeout: float = 90) -> dict:
    """Run `code` in a fresh interpreter; it must print one JSON line last."""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    try:
        p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        test.fail(f"child did not finish in {timeout} s (deadlock?)\n{e.stdout}\n{e.stderr}")
    test.assertEqual(p.returncode, 0, p.stdout + p.stderr)
    return json.loads(p.stdout.strip().splitlines()[-1])


# Starts a worker thread in a nodebridge environment, runs WORKER_JS in it and resolves with
# the object it posts. WD_JSON: workerData as JSON.
LAUNCH_WORKER_JS = (
    "new Promise((ok, fail) => {"
    " const { Worker } = require('worker_threads');"
    " const w = new Worker(WORKER_JS, { eval: true, workerData: JSON.parse(WD_JSON) });"
    " w.on('message', ok); w.on('error', fail); })")

OWNER_VALUE_JS = "String(globalThis[Symbol.for('nodebridge.owner')])"


@unittest.skipIf(skip_reason(), skip_reason() or "")
class OwnerRecordTrustTests(unittest.TestCase):
    """Only live records registered by nodebridge are ever used (fix: forged records)."""

    def test_forged_record_is_ignored_by_plain_node(self):
        node = nodebridge.node_exe()
        if not node or not os.path.isfile(node):
            self.skipTest("no node executable")
        script = textwrap.dedent("""
            // A plain node process has no nodebridge: the value must never be dereferenced.
            Object.defineProperty(globalThis, Symbol.for('nodebridge.owner'),
                                  { value: 0xdeadbeefn });
            const pb = require(process.env.PB);
            const ex = pb.runPython('x = 41 + 1');
            console.log(JSON.stringify({ owned: pb.ownedByNodebridge, x: ex.x }));
        """)
        env = dict(os.environ, PB=str(PYBRIDGE), PYTHONHOME=sys.base_prefix,
                   PATH=sys.base_prefix + os.pathsep + os.environ.get("PATH", ""))
        env.pop("PYTHONPATH", None)
        p = subprocess.run([node, "-e", script], env=env, capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(json.loads(p.stdout.strip().splitlines()[-1]),
                         {"owned": False, "x": 42})

    def test_worker_threads_need_a_live_record(self):
        code = textwrap.dedent(f"""
            import json, sys
            sys.path.insert(0, {str(load_nodebridge.package_root())!r})
            import nodebridge
            WORKER_JS = '''
            const {{ workerData: wd, parentPort }} = require('worker_threads');
            if (wd.owner !== null)
              Object.defineProperty(globalThis, Symbol.for('nodebridge.owner'),
                                    {{ value: BigInt(wd.owner) }});
            let r;
            try {{
              const pb = require(wd.PB);
              const ex = pb.runPython('import threading\\\\nident = threading.get_ident()');
              r = {{ ok: pb.ownedByNodebridge, ident: ex.ident }};
            }} catch (e) {{ r = {{ error: e.message }}; }}
            parentPort.postMessage(r);
            '''
            js = nodebridge.NodeInterpreter()
            js.set("WORKER_JS", WORKER_JS)
            live = js.run({OWNER_VALUE_JS!r})
            stale_js = nodebridge.NodeInterpreter()
            stale = stale_js.run({OWNER_VALUE_JS!r})
            stale_js.close()                      # environment disposed: record unpublished
            out = {{}}
            for name, owner in [("none", None), ("forged", "12345"), ("stale", stale),
                                ("live", live)]:
                js.set("WD_JSON", json.dumps({{"PB": {str(PYBRIDGE)!r}, "owner": owner}}))
                out[name] = js.run({LAUNCH_WORKER_JS!r}, await_result=True).to_python()
            js.close()
            print(json.dumps(out))
        """)
        r = run_python_child(self, code)
        self.assertIn("not created by nodebridge", r["none"]["error"])
        self.assertIn("not a live nodebridge owner record", r["forged"]["error"])
        self.assertIn("not a live nodebridge owner record", r["stale"]["error"])
        self.assertIs(r["live"]["ok"], True)        # adopted the parent's record


if __name__ == "__main__":
    unittest.main()