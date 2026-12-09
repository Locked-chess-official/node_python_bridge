"""Real parallelism: different NodeInterpreters run JavaScript at the same time on different
Python threads (the Node.js worker_threads model: one isolate per thread), on GIL and
free-threaded builds alike; calls on one interpreter stay serialised and thread-safe.

    python test/test_parallel.py -v
"""
from __future__ import annotations

import gc
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import load_nodebridge  # noqa: E402
load_nodebridge.ensure_import()

from nodebridge import NodeInterpreter  # noqa: E402

# CPU-bound JS returning the wall-clock interval (ms since the epoch) it ran in.
BUSY = ("(function busy(n) { const t0 = Date.now(); let s = 0;"
        " for (let i = 0; i < n; i++) s = (s + i * i) % 1000003;"
        " return [t0, Date.now(), s]; })")

TARGET_SECONDS = 0.4


def calibrate() -> int:
    """Iterations for one busy() call of about TARGET_SECONDS."""
    with NodeInterpreter() as js:
        busy = js.run(BUSY)
        n = 1_000_000
        while True:
            t0 = time.perf_counter()
            busy(n)
            dt = time.perf_counter() - t0
            if dt >= 0.1 or n >= 2_000_000_000:
                break
            n *= 4
        return max(1, int(n * TARGET_SECONDS / max(dt, 1e-3)))


@unittest.skipIf((os.cpu_count() or 1) < 2, "needs at least 2 CPUs")
class ParallelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.N = calibrate()

    def _run_parallel(self, interps):
        busy = [js.run(BUSY) for js in interps]
        for b in busy:                       # warm up (JIT) before measuring
            b(self.N // 20)
        barrier = threading.Barrier(len(busy))
        results, errors = [None] * len(busy), []

        def work(i):
            try:
                barrier.wait(timeout=30)
                results[i] = busy[i](self.N).to_python()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(len(busy))]
        t0 = time.perf_counter()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wall = time.perf_counter() - t0
        self.assertFalse(errors, errors)
        return results, wall, busy

    def test_two_interpreters_run_js_at_the_same_time(self):
        a, b = NodeInterpreter(), NodeInterpreter()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        results, wall, busy = self._run_parallel([a, b])
        (s1, e1, _), (s2, e2, _) = results
        d1, d2 = e1 - s1, e2 - s2
        overlap = min(e1, e2) - max(s1, s2)
        # serialised execution would give overlap <= 0
        self.assertGreater(overlap, 0.5 * min(d1, d2),
                           f"JS intervals barely overlap: {results}")
        # and the wall time is clearly below running them one after the other
        t0 = time.perf_counter()
        busy[0](self.N)
        busy[1](self.N)
        serial = time.perf_counter() - t0
        self.assertLess(wall, 0.85 * serial, f"parallel {wall:.3f}s vs serial {serial:.3f}s")

    def test_four_interpreters_scale(self):
        if (os.cpu_count() or 1) < 4:
            self.skipTest("needs at least 4 CPUs")
        interps = [NodeInterpreter() for _ in range(4)]
        for js in interps:
            self.addCleanup(js.close)
        results, _, _ = self._run_parallel(interps)
        starts = [r[0] for r in results]
        ends = [r[1] for r in results]
        self.assertGreater(min(ends) - max(starts), 0, f"not all four overlapped: {results}")

    def test_python_threads_keep_running_while_js_runs(self):
        # The calling thread detaches from Python while JS runs, so a pure-Python thread makes
        # progress (on GIL builds it would otherwise be starved for the whole call).
        with NodeInterpreter() as js:
            busy = js.run(BUSY)
            busy(self.N // 20)
            stop = threading.Event()
            count = [0]

            def spin():
                while not stop.is_set():
                    count[0] += 1

            t = threading.Thread(target=spin)
            t.start()
            try:
                time.sleep(0.05)
                before = count[0]
                busy(self.N)
                during = count[0] - before
            finally:
                stop.set()
                t.join()
            self.assertGreater(during, 10_000, during)

    def test_parallel_create_use_close(self):
        errors, results = [], {}

        def work(k):
            try:
                for r in range(3):
                    with NodeInterpreter() as js:
                        js.run(f"var k = {k}; var r = {r}")
                        results[(k, r)] = js.run("k * 10 + r")
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=work, args=(k,)) for k in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errors, errors)
        self.assertEqual(results, {(k, r): k * 10 + r for k in range(6) for r in range(3)})


class SameInterpreterTests(unittest.TestCase):
    """One isolate is single-threaded: calls on one interpreter never overlap."""

    def test_calls_on_one_interpreter_are_serialised(self):
        with NodeInterpreter() as js:
            js.run("var inside = 0, maxInside = 0, n = 0;"
                   "function enter(k) { inside++; maxInside = Math.max(maxInside, inside);"
                   "  let s = 0; for (let i = 0; i < 20000; i++) s += i; n++; inside--; return k; }")
            errors = []

            def work(k):
                try:
                    f = js.get("enter")
                    for _ in range(100):
                        assert f(k) == k
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=work, args=(k,)) for k in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertFalse(errors, errors)
            self.assertEqual(js["n"], 800)
            self.assertEqual(js["maxInside"], 1)

    def test_gc_of_objects_never_waits_for_a_busy_interpreter(self):
        # While another thread runs long JS on `js`, dropping its NodeObjects (and gc.collect())
        # must not block: the handles are queued and released by the next call.
        n = calibrate()
        with NodeInterpreter() as js:
            busy = js.run(BUSY)
            objs = [js.run("({i: %d})" % i) for i in range(200)]
            started = threading.Event()
            done = []

            def long_call():
                started.set()
                done.append(busy(n * 2))

            t = threading.Thread(target=long_call)
            t.start()
            started.wait()
            time.sleep(0.05)
            t0 = time.perf_counter()
            del objs
            gc.collect()
            freed_in = time.perf_counter() - t0
            still_busy = t.is_alive()
            t.join()
            self.assertTrue(done)
            if still_busy:
                self.assertLess(freed_in, TARGET_SECONDS, "dealloc waited for the busy isolate")
            # the interpreter is fine afterwards and the queued handles are gone
            self.assertEqual(js.run("[1, 2, 3].length"), 3)

    def test_close_waits_for_a_running_call(self):
        n = calibrate()
        js = NodeInterpreter()
        busy = js.run(BUSY)
        # signals (through a file, readable without the interpreter) that the call is running
        signal_busy = js.run("(function (n, path) { require('fs').writeFileSync(path, 'x');"
                             " return busy(n)[2]; })")      # a number: no follow-up call
        js.set("busy", busy)
        out, errors = [], []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        flag = os.path.join(tmp.name, "running")

        def long_call():
            try:
                out.append(signal_busy(n, flag))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        t = threading.Thread(target=long_call)
        t.start()
        deadline = time.monotonic() + 30
        while not os.path.exists(flag) and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(os.path.exists(flag))
        js.close()                      # waits (detached) for the running call, then shuts down
        t.join()
        self.assertTrue(js.closed)
        self.assertFalse(errors, errors)
        self.assertEqual(len(out), 1)
        self.assertIsInstance(out[0], int)
        with self.assertRaises(RuntimeError):
            js.run("1")

    def test_objects_stay_bound_to_their_interpreter_across_threads(self):
        a, b = NodeInterpreter(), NodeInterpreter()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        obj = a.run("({x: 1})")
        err = []

        def work():
            try:
                b.set("y", obj)
            except ValueError as e:
                err.append(e)

        t = threading.Thread(target=work)
        t.start()
        t.join()
        self.assertEqual(len(err), 1)


if __name__ == "__main__":
    unittest.main()
