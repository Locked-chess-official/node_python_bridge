"""nodebridge refuses to load in CPython subinterpreters: importing it there fails with
ImportError. Other Node.js addons that call back into Python use PyGILState_* (always the main
interpreter), so running nodebridge inside a subinterpreter would break them.

Covered paths:
  * PEP 734 ``concurrent.interpreters`` (3.14+; isolated, own GIL): CPython itself rejects the
    extension because of Py_mod_multiple_interpreters = NOT_SUPPORTED (3.12+).
  * the low-level ``_interpreters`` module (3.13+), with the "isolated" and the "legacy" config
    (legacy: shared GIL, does not check multi-interpreter support, so the runtime check in the
    module's exec slot must reject it), and ``_xxsubinterpreters`` (3.10-3.12, legacy semantics).

    python test/test_subinterpreters.py -v
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import load_nodebridge  # noqa: E402
load_nodebridge.ensure_import()

import nodebridge  # noqa: E402,F401  (loads fine in the main interpreter)

try:
    from concurrent import interpreters  # 3.14+
except ImportError:
    interpreters = None
try:
    import _interpreters  # 3.13+
except ImportError:
    _interpreters = None
try:
    import _xxsubinterpreters  # 3.10-3.12
except ImportError:
    _xxsubinterpreters = None

IMPORT_CODE = (f"import sys\nsys.path.insert(0, {str(load_nodebridge.package_root())!r})\n"
               "import nodebridge\n")


def import_error_info(exc) -> tuple[str | None, str]:
    """(exception type name, message) of the exception raised inside a subinterpreter."""
    info = getattr(exc, "excinfo", None)          # concurrent.interpreters.ExecutionFailed
    if info is not None:
        return info.type.__name__, info.msg
    if isinstance(exc, dict):                     # older _interpreters.exec result
        t = exc.get("type")
        return getattr(t, "__name__", None) or exc.get("__name__"), exc.get("msg", "")
    t = getattr(exc, "type", None)                # _interpreters.InterpreterError
    name = getattr(t, "__name__", None) or (t if isinstance(t, str) else None)
    msg = getattr(exc, "msg", None) or str(exc)
    if name is None:
        # 3.10 _xxsubinterpreters.RunFailedError: "<class 'ImportError'>: message"
        m = re.match(r"<class '([\w.]+)'>: (.*)", str(exc), re.S)
        if m:
            name, msg = m.group(1).rsplit(".", 1)[-1], m.group(2)
    return name, msg


class MainInterpreterStillWorksTest(unittest.TestCase):
    def test_main_interpreter_loads_and_runs(self):
        with nodebridge.NodeInterpreter() as js:
            self.assertEqual(js.run("6 * 7"), 42)


@unittest.skipIf(interpreters is None, "concurrent.interpreters needs Python 3.14+")
class ConcurrentInterpretersTest(unittest.TestCase):
    def test_import_in_subinterpreter_raises_importerror(self):
        interp = interpreters.create()
        self.addCleanup(interp.close)
        with self.assertRaises(interpreters.ExecutionFailed) as cm:
            interp.exec(IMPORT_CODE)
        name, msg = import_error_info(cm.exception)
        self.assertEqual(name, "ImportError", str(cm.exception))
        self.assertIn("subinterpreter", msg)

    def test_failed_import_leaves_subinterpreter_usable(self):
        interp = interpreters.create()
        self.addCleanup(interp.close)
        for _ in range(2):                        # a failed import is not cached
            with self.assertRaises(interpreters.ExecutionFailed):
                interp.exec(IMPORT_CODE)
        interp.exec("x = 6 * 7")                  # the subinterpreter still works

    def test_main_interpreter_unaffected_by_failed_subinterpreter_import(self):
        interp = interpreters.create()
        self.addCleanup(interp.close)
        with self.assertRaises(interpreters.ExecutionFailed):
            interp.exec(IMPORT_CODE)
        with nodebridge.NodeInterpreter() as js:
            self.assertEqual(js.run("'ok'"), "ok")


@unittest.skipIf(_interpreters is None, "needs the _interpreters module (3.13+)")
class LowLevelInterpretersTest(unittest.TestCase):
    def check_rejected(self, config: str):
        iid = _interpreters.create(config)
        try:
            try:
                err = _interpreters.exec(iid, IMPORT_CODE)
            except Exception as e:  # noqa: BLE001  (some versions raise instead of returning)
                err = e
            self.assertIsNotNone(err, f"{config}: import nodebridge succeeded in a subinterpreter")
            name, msg = import_error_info(err)
            self.assertEqual(name, "ImportError", f"{config}: {err!r}")
            self.assertIn("subinterpreter", msg)
            # the subinterpreter is still usable afterwards
            self.assertIsNone(_interpreters.exec(iid, "x = 1"))
        finally:
            _interpreters.destroy(iid)

    def test_isolated_subinterpreter_rejects_import(self):
        self.check_rejected("isolated")

    def test_legacy_subinterpreter_rejects_import(self):
        self.check_rejected("legacy")


@unittest.skipIf(_xxsubinterpreters is None, "needs _xxsubinterpreters (3.10-3.12)")
class LegacySubinterpreterTest(unittest.TestCase):
    """Python 3.10-3.12: _xxsubinterpreters creates legacy subinterpreters (shared GIL)."""

    def test_import_in_subinterpreter_raises_importerror(self):
        iid = _xxsubinterpreters.create()
        try:
            with self.assertRaises(RuntimeError) as cm:   # _xxsubinterpreters.RunFailedError
                _xxsubinterpreters.run_string(iid, IMPORT_CODE)
            name, msg = import_error_info(cm.exception)
            self.assertEqual(name, "ImportError", repr(cm.exception))
            self.assertIn("subinterpreter", msg)
            _xxsubinterpreters.run_string(iid, "x = 1")
        finally:
            _xxsubinterpreters.destroy(iid)


if __name__ == "__main__":
    unittest.main()