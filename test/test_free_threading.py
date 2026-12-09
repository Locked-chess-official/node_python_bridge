"""Multithreaded stress for free-threaded CPython (3.13t+). Skips on GIL builds."""
from __future__ import annotations

import os
import sys
import sysconfig
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__)))
import load_nodebridge  # noqa: E402
load_nodebridge.ensure_import()
import nodebridge  # noqa: E402

FREE = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))


@unittest.skipUnless(FREE, "not a free-threaded build")
class FreeThreadingTests(unittest.TestCase):
    def test_gil_stays_disabled(self):
        # Importing and using the module must not re-enable the GIL.
        with nodebridge.NodeInterpreter() as js:
            js.run("var n = 0")
        self.assertTrue(sys._is_gil_enabled() is False)  # type: ignore[attr-defined]

    def test_many_threads_share_one_interpreter(self):
        errors = []
        with nodebridge.NodeInterpreter() as js:
            js.run("var n = 0")
            barrier = threading.Barrier(16)

            def work():
                try:
                    barrier.wait(timeout=10)
                    for _ in range(50):
                        js.run("n += 1")
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=work) for _ in range(16)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertFalse(errors, errors)
            # Calls on one interpreter are serialised by its isolate lock, so the counter is exact.
            self.assertEqual(js["n"], 16 * 50)

    def test_isolated_interpreters_on_separate_threads(self):
        errors = []
        results = {}

        def work(i):
            try:
                with nodebridge.NodeInterpreter() as js:
                    js.run(f"var id = {i}; var n = 0")
                    for _ in range(20):
                        js.run("n += 1")
                    results[i] = (js["id"], js["n"])
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errors, errors)
        self.assertEqual(len(results), 8)
        for i in range(8):
            self.assertEqual(results[i], (i, 20))


if __name__ == "__main__":
    unittest.main()
