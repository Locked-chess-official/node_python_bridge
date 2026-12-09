"""node.exe-style shutdown of the embedded Node.js (atexit / close / shutdown / del).

Every scenario runs in a fresh ``python -c`` subprocess because the point is what happens
when *Python exits*. JS reports what it did by appending to a marker file (stdout of a
child that is being torn down is not a reliable witness).

    python test/test_shutdown.py -v

Optional: NODEBRIDGE_TEST_ADDON_DIR=<dir containing node_modules/zeromq> enables the
zeromq un-awaited bind() regression (0xC0000409 on Windows before the drain existed).
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import load_nodebridge
load_nodebridge.ensure_import()

PRELUDE = textwrap.dedent("""
    import os, sys
    import nodebridge
    MARK = os.environ['NB_MARK']
    ni = nodebridge.NodeInterpreter(cwd=os.environ.get('NB_CWD') or os.getcwd())
    ni.set('MARK', MARK)
""")


def zmq_dir():
    d = os.environ.get("NODEBRIDGE_TEST_ADDON_DIR")
    if not d and sys.platform == "win32":
        cand = Path(tempfile.gettempdir()) / "nbw_addon_inv" / "proj"
        d = str(cand) if cand.is_dir() else None
    if d and (Path(d) / "node_modules" / "zeromq").is_dir():
        return d
    return None


class ShutdownTests(unittest.TestCase):
    def run_py(self, body, timeout_env=None, cwd=None, limit=60):
        with tempfile.TemporaryDirectory() as tmp:
            mark = os.path.join(tmp, "mark.txt")
            env = load_nodebridge.subprocess_env({"NB_MARK": mark, "PYTHONUNBUFFERED": "1"})
            if cwd:
                env["NB_CWD"] = cwd
            env.pop("NODEBRIDGE_EXIT_TIMEOUT", None)
            if timeout_env is not None:
                env["NODEBRIDGE_EXIT_TIMEOUT"] = str(timeout_env)
            t0 = time.monotonic()
            p = subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(body)],
                               env=env, capture_output=True, text=True, timeout=limit)
            took = time.monotonic() - t0
            lines = []
            if os.path.exists(mark):
                lines = Path(mark).read_text(encoding="utf-8").split()
            return p, lines, took

    def assertClean(self, p):
        self.assertEqual(p.returncode, 0, f"rc={p.returncode}\nstdout={p.stdout}\nstderr={p.stderr}")

    def test_pending_timer_runs_before_exit(self):
        p, lines, _ = self.run_py("""
            ni.run("const fs=require('fs');"
                   "setTimeout(()=>fs.appendFileSync(MARK,'timer\\\\n'),150);"
                   "process.on('beforeExit',()=>fs.appendFileSync(MARK,'beforeExit\\\\n'));"
                   "process.on('exit',c=>fs.appendFileSync(MARK,'exit-'+c+'\\\\n'))")
            print('python-done')
        """)
        self.assertClean(p)
        self.assertEqual(lines[:3], ["timer", "beforeExit", "exit-0"], lines)

    def test_before_exit_can_schedule_more_work(self):
        p, lines, _ = self.run_py("""
            ni.run("const fs=require('fs'); let n=0;"
                   "process.on('beforeExit',()=>{ if(n<3){ n++; setTimeout(()=>fs.appendFileSync(MARK,'w'+n+'\\\\n'),20);} });"
                   "process.on('exit',c=>fs.appendFileSync(MARK,'exit-'+c+'\\\\n'))")
        """)
        self.assertClean(p)
        self.assertEqual(lines, ["w1", "w2", "w3", "exit-0"], lines)

    def test_process_exit_code_is_returned_not_applied(self):
        p, lines, _ = self.run_py("""
            ni.run("process.exitCode = 3; process.on('exit',c=>require('fs').appendFileSync(MARK,'exit-'+c+'\\\\n'))")
            rc = ni.shutdown()
            print('rc', rc, ni.exit_code, ni.timed_out, ni.closed)
            assert rc == 3 and ni.exit_code == 3 and ni.timed_out is False and ni.closed
        """)
        self.assertClean(p)  # Python's own exit status is untouched
        self.assertIn("rc 3 3 False True", p.stdout)
        self.assertEqual(lines, ["exit-3"], lines)

    def test_process_exit_from_js_does_not_kill_python(self):
        p, lines, _ = self.run_py("""
            ni.run("process.on('exit',c=>require('fs').appendFileSync(MARK,'exit-'+c+'\\\\n'));"
                   "setTimeout(()=>{ require('fs').appendFileSync(MARK,'t\\\\n'); process.exit(5); },50);"
                   "setTimeout(()=>require('fs').appendFileSync(MARK,'never\\\\n'),400)")
            rc = ni.shutdown()
            print('rc', rc, ni.exit_code)
            print('still-alive')
        """)
        self.assertClean(p)
        self.assertIn("rc 5 5", p.stdout)
        self.assertIn("still-alive", p.stdout)
        self.assertEqual(lines, ["t", "exit-5"], lines)

    def test_context_manager_and_close_drain(self):
        p, lines, _ = self.run_py("""
            with ni as a:
                a.run("setTimeout(()=>require('fs').appendFileSync(MARK,'cm\\\\n'),80)")
            assert ni.closed and ni.exit_code == 0
            b = nodebridge.NodeInterpreter()
            b.set('MARK', MARK)
            b.run("setTimeout(()=>require('fs').appendFileSync(MARK,'close\\\\n'),80)")
            b.close()
        """)
        self.assertClean(p)
        self.assertEqual(lines, ["cm", "close"], lines)

    def test_dealloc_drains(self):
        p, lines, _ = self.run_py("""
            import gc
            ni.run("setTimeout(()=>require('fs').appendFileSync(MARK,'del\\\\n'),80)")
            del ni
            gc.collect()
        """)
        self.assertClean(p)
        self.assertEqual(lines, ["del"], lines)

    def test_gil_is_released_while_draining(self):
        # A daemon thread keeps running while atexit drains a 600 ms timer: only possible
        # if the GIL is left during the event-loop spin.
        # Python and JS must not append to the SAME file: on Windows the CRT emulates O_APPEND
        # (seek to end, then write), so a concurrent 'py\n' can overwrite JS's 'js\n' (same
        # length) and the marker silently disappears. The thread writes its own file; the timer
        # records how many ticks it saw into MARK.
        p, lines, _ = self.run_py("""
            import threading, time
            PYMARK = MARK + '.py'
            ni.set('PYMARK', PYMARK)
            def spam():
                while True:
                    with open(PYMARK, 'a') as f:
                        f.write('py\\n')
                    time.sleep(0.03)
            threading.Thread(target=spam, daemon=True).start()
            ni.run("setTimeout(()=>{const fs=require('fs');"
                   "const n=fs.existsSync(PYMARK)?fs.readFileSync(PYMARK,'utf8').split('\\\\n').filter(Boolean).length:0;"
                   "fs.appendFileSync(MARK,'js '+n+'\\\\n')},600)")
        """)
        self.assertClean(p)
        self.assertEqual(len(lines), 2, lines)
        self.assertEqual(lines[0], "js", lines)
        self.assertGreaterEqual(int(lines[1]), 5, lines)

    def test_endless_interval_hits_timeout_atexit(self):
        p, lines, took = self.run_py("""
            ni.run("setInterval(()=>require('fs').appendFileSync(MARK,'tick\\\\n'),50)")
        """, timeout_env="1")
        self.assertClean(p)
        self.assertTrue(lines and set(lines) == {"tick"}, lines)
        self.assertLess(took, 30)

    def test_endless_interval_timeout_kwarg_and_flag(self):
        p, lines, took = self.run_py("""
            ni.run("setInterval(()=>{},20)")
            t0 = __import__('time').monotonic()
            rc = ni.shutdown(timeout=0.5)
            dt = __import__('time').monotonic() - t0
            print('rc', rc, ni.timed_out, ni.closed, 'dt<4', dt < 4)
        """, timeout_env="60")
        self.assertClean(p)
        self.assertIn("rc 1 True True dt<4 True", p.stdout)

    def test_busy_js_loop_is_terminated(self):
        p, lines, took = self.run_py("""
            ni.run("setTimeout(()=>{ for(;;){} },10)")
            ni.shutdown(timeout=0.5)
            print('timed_out', ni.timed_out)
        """)
        self.assertClean(p)
        self.assertIn("timed_out True", p.stdout)

    def test_uncaught_error_during_drain_exits_1(self):
        p, lines, _ = self.run_py("""
            ni.run("setTimeout(()=>{ throw new Error('boom-from-timer'); },30)")
            rc = ni.shutdown()
            print('rc', rc)
        """)
        self.assertClean(p)
        self.assertIn("rc 1", p.stdout)
        self.assertIn("boom-from-timer", p.stderr)

    def test_invalid_timeout(self):
        p, lines, _ = self.run_py("""
            for bad in (-1, float('nan'), 'x'):
                try:
                    ni.shutdown(timeout=bad)
                except (ValueError, TypeError):
                    pass
                else:
                    raise SystemExit('accepted %r' % (bad,))
            assert not ni.closed
            nodebridge.shutdown()
            assert ni.closed
        """)
        self.assertClean(p)

    def test_module_shutdown_is_idempotent_and_closes_all(self):
        p, lines, _ = self.run_py("""
            other = nodebridge.NodeInterpreter()
            other.run("setTimeout(()=>require('fs').appendFileSync(process.env.NB_MARK,'other\\\\n'),60)")
            nodebridge.shutdown(); nodebridge.shutdown()
            assert ni.closed and other.closed
        """)
        self.assertClean(p)
        self.assertEqual(lines, ["other"], lines)

    def test_atexit_hook_is_a_c_function_object(self):
        # The hook is a C function object (PyCFunction_New) registered with atexit at import
        # time; unregistering a different callable leaves it in place, and it still runs.
        p, lines, _ = self.run_py("""
            import atexit
            assert atexit._ncallbacks() >= 1
            atexit.unregister(nodebridge.shutdown)
            assert atexit._ncallbacks() >= 1
            ni.run("process.on('exit',c=>require('fs').appendFileSync(MARK,'exit-'+c+'\\\\n'))")
            print('ncallbacks', atexit._ncallbacks())
        """)
        self.assertClean(p)
        self.assertEqual(lines, ["exit-0"], lines)

    def test_every_open_interpreter_drains_at_exit(self):
        p, lines, _ = self.run_py("""
            others = [nodebridge.NodeInterpreter() for _ in range(3)]
            for i, o in enumerate(others):
                o.set('MARK', MARK)
                o.run("setTimeout(()=>require('fs').appendFileSync(MARK,'o%d\\\\n'),50)" % i)
        """)
        self.assertClean(p)
        self.assertEqual(sorted(lines), ["o0", "o1", "o2"], lines)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only: native-addon (cmake-js / node.dll) teardown regression, 0xC0000409")
    @unittest.skipUnless(zmq_dir(), "needs NODEBRIDGE_TEST_ADDON_DIR with node_modules/zeromq")
    def test_zeromq_unawaited_bind_then_exit(self):
        for i in range(5):
            with self.subTest(i=i):
                p, lines, _ = self.run_py("""
                    ni.run("const z=require('zeromq'); globalThis.s=new z.Reply(); s.bind('tcp://127.0.0.1:*');"
                           "require('fs').appendFileSync(MARK,'bound-requested\\\\n')")
                    print('python-done')
                """, cwd=zmq_dir(), timeout_env="10")
                self.assertClean(p)
                self.assertIn("python-done", p.stdout)
                self.assertEqual(lines[:1], ["bound-requested"])


if __name__ == "__main__":
    unittest.main()
