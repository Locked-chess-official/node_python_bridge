"""nodebridge inside CPython subinterpreters (PEP 734 ``concurrent.interpreters``, 3.14+; the
private ``_interpreters`` module on 3.13). Each subinterpreter gets its own module state,
types and atexit hook; with a per-interpreter GIL, their Node.js work runs in parallel.

    python test/test_subinterpreters.py -v
"""
from __future__ import annotations

import os
import sys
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

try:
    from concurrent import interpreters  # 3.14+
except ImportError:
    interpreters = None
try:
    import _interpreters  # 3.13+
except ImportError:
    _interpreters = None

PRELUDE = (f"import sys\nsys.path.insert(0, {str(load_nodebridge.package_root())!r})\n"
           "import nodebridge\n")

BUSY = ("(function busy(n) { const t0 = Date.now(); let s = 0;"
        " for (let i = 0; i < n; i++) s = (s + i * i) % 1000003;"
        " return [t0, Date.now(), s]; })")


def busy_iterations() -> int:
    from test_parallel import calibrate
    return calibrate()


@unittest.skipIf(interpreters is None, "concurrent.interpreters needs Python 3.14+")
class SubinterpreterTests(unittest.TestCase):
    def new_interp(self):
        interp = interpreters.create()   # isolated: own GIL, check_multi_interp_extensions
        self.addCleanup(interp.close)
        return interp

    def test_import_and_run(self):
        interp = self.new_interp()
        q = interpreters.create_queue()
        interp.prepare_main(q=q)
        interp.exec(PRELUDE + textwrap.dedent("""
            js = nodebridge.NodeInterpreter()
            js.run("var x = 6")
            q.put(js.run("x * 7"))
            q.put(js.run("import os from 'node:os'; typeof os.platform()"))
            try:
                js.run("throw new TypeError('sub-boom')")
            except nodebridge.JSError as e:
                q.put(e.js_name)
            js.close()
            q.put(js.closed)
        """))
        self.assertEqual(q.get(timeout=60), 42)
        self.assertEqual(q.get(timeout=60), "string")
        self.assertEqual(q.get(timeout=60), "TypeError")
        self.assertIs(q.get(timeout=60), True)

    def test_main_and_subinterpreter_are_independent(self):
        with nodebridge.NodeInterpreter() as main_js:
            main_js.run("var who = 'main'")
            interp = self.new_interp()
            q = interpreters.create_queue()
            interp.prepare_main(q=q)
            interp.exec(PRELUDE + textwrap.dedent("""
                js = nodebridge.NodeInterpreter()
                js.run("var who = 'sub'")
                q.put(js["who"])
                nodebridge.shutdown()          # only this interpreter's NodeInterpreters
                q.put(js.closed)
            """))
            self.assertEqual(q.get(timeout=60), "sub")
            self.assertIs(q.get(timeout=60), True)
            self.assertFalse(main_js.closed)
            self.assertEqual(main_js["who"], "main")

    def test_atexit_runs_when_the_subinterpreter_is_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            mark = os.path.join(tmp, "mark.txt")
            interp = interpreters.create()
            interp.prepare_main(mark=mark)
            interp.exec(PRELUDE + textwrap.dedent("""
                js = nodebridge.NodeInterpreter()
                js.set('MARK', mark)
                js.run("const fs = require('fs');"
                       "setTimeout(() => fs.appendFileSync(MARK, 'timer\\\\n'), 50);"
                       "process.on('exit', c => fs.appendFileSync(MARK, 'exit-' + c + '\\\\n'))")
            """))
            interp.close()                     # Py_EndInterpreter -> atexit -> node.exe-style drain
            self.assertEqual(Path(mark).read_text(encoding="utf-8").split(), ["timer", "exit-0"])

    def test_subinterpreters_run_js_in_parallel(self):
        if (os.cpu_count() or 1) < 2:
            self.skipTest("needs at least 2 CPUs")
        n = busy_iterations()
        subs = [self.new_interp() for _ in range(2)]
        queues = []
        for sub in subs:
            q = interpreters.create_queue()
            queues.append(q)
            sub.prepare_main(q=q, n=n)
            sub.exec(PRELUDE + f"js = nodebridge.NodeInterpreter()\nbusy = js.run({BUSY!r})\nbusy(n // 20)\n")
        barrier = threading.Barrier(2)
        errors = []

        def work(sub):
            try:
                barrier.wait(timeout=30)
                sub.exec("r = busy(n).to_python(); q.put((r[0], r[1]))")
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=work, args=(s,)) for s in subs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errors, errors)
        (s1, e1), (s2, e2) = (q.get(timeout=60) for q in queues)
        overlap = min(e1, e2) - max(s1, s2)
        self.assertGreater(overlap, 0.5 * min(e1 - s1, e2 - s2), [(s1, e1), (s2, e2)])
        for sub in subs:
            sub.exec("js.close()")

    def test_many_subinterpreters_on_threads(self):
        errors = []

        def work(k):
            try:
                sub = interpreters.create()
                try:
                    q = interpreters.create_queue()
                    sub.prepare_main(q=q, k=k)
                    sub.exec(PRELUDE + textwrap.dedent("""
                        with nodebridge.NodeInterpreter() as js:
                            js.run(f"var k = {k}")
                            q.put(js.run("k * 2"))
                    """))
                    assert q.get(timeout=60) == 2 * k
                finally:
                    sub.close()
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))

        threads = [threading.Thread(target=work, args=(k,)) for k in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])


@unittest.skipIf(interpreters is not None or _interpreters is None,
                 "covered by SubinterpreterTests / no _interpreters module")
class LowLevelSubinterpreterTests(unittest.TestCase):
    """Python 3.13: the private _interpreters module (isolated config, own GIL by default)."""

    def test_import_and_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out.txt")
            iid = _interpreters.create()
            try:
                code = PRELUDE + textwrap.dedent(f"""
                    with nodebridge.NodeInterpreter() as js:
                        r = js.run("6 * 7")
                    open({out!r}, "w").write(str(r))
                """)
                err = _interpreters.exec(iid, code)
                self.assertIsNone(err, err)
            finally:
                _interpreters.destroy(iid)
            self.assertEqual(Path(out).read_text(), "42")


if __name__ == "__main__":
    unittest.main()
