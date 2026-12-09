"""Tests for the Python -> Node.js bridge.

    python test/test_interpreter.py -v       (or: python -m pytest test)

Build first:  python compile.py   (in-place). If nodebridge is already importable
(an installed wheel, PYTHONPATH, ...), that copy is used instead of src/.
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import load_nodebridge
load_nodebridge.ensure_import()

import nodebridge  # noqa: E402
from nodebridge import JSError, NodeInterpreter, NodeObject  # noqa: E402

FIXTURES = HERE / "fixtures"


class IsolationTests(unittest.TestCase):
    """(a) two interpreter objects have isolated globals."""

    def test_globals_are_isolated(self):
        a, b = NodeInterpreter(), NodeInterpreter()
        try:
            a.run("var shared = 'from a'; globalThis.onlyA = 1; let lexA = 10;")
            b.run("var shared = 'from b';")
            self.assertEqual(a.run("shared"), "from a")
            self.assertEqual(b.run("shared"), "from b")
            self.assertEqual(b.run("typeof onlyA"), "undefined")
            self.assertEqual(b.run("typeof lexA"), "undefined")
            self.assertNotIn("onlyA", b)
            self.assertIn("onlyA", a)
        finally:
            a.close()
            b.close()

    def test_builtins_are_per_interpreter(self):
        with NodeInterpreter() as a, NodeInterpreter() as b:
            a.run("Array.prototype.sneaky = () => 'patched'")
            self.assertEqual(a.run("[].sneaky()"), "patched")
            self.assertEqual(b.run("typeof [].sneaky"), "undefined")

    def test_objects_cannot_cross_interpreters(self):
        with NodeInterpreter() as a, NodeInterpreter() as b:
            obj = a.run("({x: 1})")
            with self.assertRaises(ValueError):
                b.set("stolen", obj)


class SharedNamespaceTests(unittest.TestCase):
    """(b) every run() of one interpreter shares one namespace."""

    def setUp(self):
        self.js = NodeInterpreter()

    def tearDown(self):
        self.js.close()

    def test_var_function_let_const_persist(self):
        self.js.run("var a = 1; function inc(x) { return x + 1; }")
        self.js.run("let b = 2; const c = 3; class Point { constructor(x) { this.x = x; } }")
        self.assertEqual(self.js.run("inc(a) + b + c"), 7)
        self.assertEqual(self.js.run("new Point(5).x"), 5)
        self.js.run("a = inc(a); b += 10")
        self.assertEqual(self.js.run("[a, b]").to_python(), [2, 12])

    def test_get_set_from_python(self):
        self.js.run("let lexical = 'L'; var v = 'V';")
        self.assertEqual(self.js.get("lexical"), "L")
        self.assertEqual(self.js["v"], "V")
        self.js["fromPy"] = {"n": 42, "list": [1, 2.5, "x", None, True]}
        self.assertEqual(self.js.run("fromPy.n + fromPy.list.length"), 47)
        self.js.set("lexical", "changed")
        self.assertEqual(self.js.run("lexical"), "changed")
        with self.assertRaises(KeyError):
            self.js.get("doesNotExist")
        self.assertIsNone(self.js.get("doesNotExist", None))

    def test_functions_and_objects(self):
        f = self.js.run("(x, y) => x * y")
        self.assertIsInstance(f, NodeObject)
        self.assertEqual(f(6, 7), 42)
        m = self.js.run("new Map([['k', 'v']])")
        # NodeObject's own methods (get/set/call/keys/...) shadow JS names of the
        # same name; use item access for those. `this` is bound to the Map.
        self.assertEqual(m["get"]("k"), "v")
        self.assertEqual(m.has("k"), True)
        self.assertEqual(m.size, 1)
        self.assertEqual(self.js.run("({a: [1, {b: 2}]})").to_python(), {"a": [1, {"b": 2}]})

    def test_errors(self):
        with self.assertRaises(JSError) as cm:
            self.js.run("throw new TypeError('boom')")
        self.assertEqual(cm.exception.js_name, "TypeError")
        self.assertIn("boom", str(cm.exception))
        with self.assertRaises(JSError):
            self.js.run("this is not javascript")
        # still usable afterwards
        self.assertEqual(self.js.run("1 + 1"), 2)

    def test_promises_and_timers(self):
        self.assertEqual(self.js.run("new Promise(r => setTimeout(() => r(99), 10))",
                                     await_result=True), 99)
        p = self.js.run("Promise.resolve('later')")
        self.assertEqual(p.wait(), "later")
        self.js.run("var ticks = 0; setTimeout(() => ticks++, 5)")
        self.js.spin_event_loop()
        self.assertEqual(self.js.run("ticks"), 1)

    def test_uncaught_errors_are_raised_not_fatal(self):
        self.js.run("setTimeout(() => { throw new Error('late boom') }, 1)")
        with self.assertRaises(JSError) as cm:
            self.js.spin_event_loop()
        self.assertIn("late boom", str(cm.exception))
        with self.assertRaises(JSError) as cm:
            self.js.run("Promise.reject(new Error('unhandled'))")
        self.assertIn("unhandled", str(cm.exception))
        with self.assertRaises(JSError) as cm:
            self.js.run("await Promise.reject(new RangeError('tla'))")
        self.assertEqual(cm.exception.js_name, "RangeError")
        self.assertEqual(self.js.run("6 * 7"), 42)     # interpreter survives

    def test_process_exit_does_not_kill_python(self):
        with NodeInterpreter() as js:
            with self.assertRaises(RuntimeError):
                js.run("process.exit(3)")
            self.assertTrue(js.closed)
            self.assertEqual(js.exit_code, 3)

    def test_run_js_was_removed(self):
        # the legacy module-level run_js() is gone; use NodeInterpreter().run() / .globals()
        self.assertFalse(hasattr(nodebridge, "run_js"))
        self.assertNotIn("run_js", nodebridge.__all__)
        with NodeInterpreter() as js:
            js.run("var legacyA = 123; var legacyB = 'hello';")
            env = js.globals()
            self.assertEqual(env["legacyA"], 123)
            self.assertEqual(env["legacyB"], "hello")


class ImportTests(unittest.TestCase):
    """(c) ESM import statements and dynamic import()."""

    def setUp(self):
        self.js = NodeInterpreter(cwd=FIXTURES)

    def tearDown(self):
        self.js.close()

    def test_static_import_builtin(self):
        r = self.js.run("import fs from 'node:fs';\n"
                        "import { join, sep } from 'node:path';\n"
                        "import * as os from 'os';\n"
                        "typeof fs.readFileSync + ':' + typeof join + ':' + typeof os.platform")
        self.assertEqual(r, "function:function:function")
        # import bindings live in the interpreter namespace for later runs
        self.assertEqual(self.js.run("join('a', 'b').replace(sep, '/')"), "a/b")

    def test_static_import_local_files(self):
        r = self.js.run("import greet, { add, PI2 } from './lib/math.mjs';\n"
                        "greet('node') + ' ' + add(2, 3) + ' ' + PI2")
        self.assertEqual(r, "hello node 5 6.28")
        r = self.js.run("import data from './lib/data.json' with { type: 'json' };\n"
                        "data.items.length")
        self.assertEqual(r, 3)
        r = self.js.run("import counter from './lib/counter.cjs'; counter.next() + counter.next()")
        self.assertEqual(r, 3)

    def test_static_import_npm_packages(self):
        r = self.js.run("import pkg, { sum, kind } from 'nb-esm-pkg';\n"
                        "import cjs from 'nb-cjs-pkg';\n"
                        "[pkg.kind, kind, sum(1, 2, 3), cjs.kind, cjs.twice(21)]")
        self.assertEqual(r.to_python(), ["esm-package", "esm-package", 6, "cjs-package", 42])

    def test_dynamic_import_and_top_level_await(self):
        r = self.js.run("const { readFileSync } = await import('node:fs');\n"
                        "const m = await import('./lib/math.mjs');\n"
                        "m.add(40, 2)")
        self.assertEqual(r, 42)
        self.assertEqual(self.js.run("typeof readFileSync"), "function")
        # import() inside a plain (non-module) script returns a promise
        self.assertEqual(self.js.run("import('nb-esm-pkg').then(m => m.kind)", await_result=True),
                         "esm-package")
        # function defined in one run, importing in a later call
        self.js.run("async function loadKind() { return (await import('nb-cjs-pkg')).kind; }")
        self.assertEqual(self.js.run("loadKind()", await_result=True), "cjs-package")

    def test_require_and_import_module_from_python(self):
        path = self.js.require("path")
        self.assertEqual(path.basename("/x/y.txt"), "y.txt")
        self.assertEqual(self.js.require("nb-cjs-pkg").twice(4), 8)
        ns = self.js.import_module("./lib/math.mjs")
        self.assertEqual(ns.add(1, 1), 2)
        self.assertEqual(ns.default("py"), "hello py")

    def test_export_and_import_meta(self):
        self.js.run("export const exported = 5; export function twice(x) { return 2 * x; }")
        self.assertEqual(self.js.run("twice(exported)"), 10)
        url = self.js.run("import.meta.url")
        self.assertTrue(url.startswith("file:"))

    def test_reimport_same_name(self):
        self.js.run("import fs from 'node:fs'")
        self.js.run("import fs from 'node:fs'")     # running the same import twice is fine
        self.assertEqual(self.js.run("typeof fs.existsSync"), "function")

    def test_import_errors(self):
        with self.assertRaises(JSError) as cm:
            self.js.run("import x from './no/such/file.mjs'")
        self.assertIn("ERR_MODULE_NOT_FOUND", str(cm.exception) + str(getattr(cm.exception, "js_value", "")))
        with self.assertRaises(JSError) as cm:
            self.js.run("import { nope } from 'node:path'")
        self.assertIn("nope", str(cm.exception))

    def test_isolated_module_state(self):
        with NodeInterpreter(cwd=FIXTURES) as other:
            self.js.run("import c from './lib/counter.cjs'; c.next(); c.next();")
            self.assertEqual(self.js.run("c.next()"), 3)
            # the other interpreter has its own module cache -> fresh counter
            self.assertEqual(other.run("import c from './lib/counter.cjs'; c.next()"), 1)



class ThreadingTests(unittest.TestCase):
    """Calls from several Python threads: each NodeInterpreter has its own isolate lock, so calls
    on one interpreter are serialised while different interpreters run in parallel (needed on
    free-threaded builds, where the module declares Py_MOD_GIL_NOT_USED)."""

    def test_concurrent_threads(self):
        import gc
        import threading

        shared = NodeInterpreter()
        self.addCleanup(shared.close)
        shared.run("var counter = 0; function bump(n) { counter += n; return counter; }")
        errors = []

        def worker(k):
            try:
                own = NodeInterpreter()
                for i in range(100):
                    shared.run("bump(1)")
                    o = shared.run("({a: [1, 2, 3], s: 'x'})")
                    assert o["a"][1] == 2
                    assert own.run(f"{i} + {k}") == i + k
                    del o
                    if i % 25 == 0:
                        gc.collect()        # NodeObject dealloc/clear racing other threads
                own.close()
            except Exception as e:          # pragma: no cover - reported below
                errors.append(repr(e))

        threads = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(shared.run("counter"), 800)

    def test_gil_stays_disabled_on_free_threaded(self):
        if not hasattr(sys, "_is_gil_enabled"):
            self.skipTest("Python < 3.13")
        import sysconfig
        if not sysconfig.get_config_var("Py_GIL_DISABLED"):
            self.skipTest("not a free-threaded build")
        self.assertFalse(sys._is_gil_enabled(), "importing nodebridge re-enabled the GIL")


if __name__ == "__main__":
    unittest.main()
