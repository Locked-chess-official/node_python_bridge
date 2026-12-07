"""Tests for `python -m nodebridge` (a small node CLI) and the npm lookup.

    python test/test_main.py -v

Build first:  python compile.py   (in-place). If nodebridge is already importable
(an installed wheel, PYTHONPATH, ...), that copy is used instead of src/.
Subprocesses (``python -m nodebridge``) load the same copy.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import load_nodebridge
load_nodebridge.ensure_import()

from nodebridge.__main__ import find_npm_cli  # noqa: E402


def cli(*args, input=None, cwd=None, env=None):
    e = load_nodebridge.subprocess_env(env)
    e["PYTHONIOENCODING"] = "utf-8"
    # Never run from the repo root: stale build products there (nodebridge.cpXY-*.pyd) would
    # shadow the package for `-m nodebridge`.
    return subprocess.run([sys.executable, "-m", "nodebridge", *args], input=input,
                          cwd=cwd or tempfile.gettempdir(), env=e,
                          capture_output=True, text=True, encoding="utf-8", timeout=180)


class MainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="nb_main_"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def write(self, name, text):
        p = self.tmp / name
        p.write_text(textwrap.dedent(text), encoding="utf-8")
        return p

    def test_version(self):
        r = cli("-v")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout.strip(), r"^v\d+\.\d+\.\d+")

    def test_help(self):
        r = cli("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("usage: python -m nodebridge", r.stdout)

    def test_eval_and_print(self):
        r = cli("-e", "console.log(1 + 1)")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "2"), r.stderr)
        r = cli("-p", "[1, 2].map(x => x * 2)")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "[ 2, 4 ]"), r.stderr)
        r = cli("-p", "'a' + 'b'")
        self.assertEqual(r.stdout.strip(), "ab")

    def test_script_argv_and_main(self):
        s = self.write("argv.js", """
            const path = require('path');
            console.log(JSON.stringify({
              args: process.argv.slice(2),
              script: path.basename(process.argv[1]),
              main: require.main === module,
              cwd: path.basename(process.cwd()),
            }));
        """)
        r = cli(str(s), "x", "--flag", "y z", cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(),
                         '{"args":["x","--flag","y z"],"script":"argv.js","main":true,"cwd":"%s"}'
                         % self.tmp.name)

    def test_relative_script_and_extensionless(self):
        self.write("rel.js", "console.log('rel ok')")
        r = cli("rel", cwd=self.tmp)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "rel ok"), r.stderr)

    def test_exit_codes(self):
        s = self.write("exit5.js", "process.exit(5)")
        self.assertEqual(cli(str(s)).returncode, 5)
        s = self.write("code3.js", "setTimeout(() => { process.exitCode = 3 }, 20)")
        self.assertEqual(cli(str(s)).returncode, 3)

    def test_event_loop_runs_to_completion(self):
        s = self.write("timer.js", "setTimeout(() => console.log('late'), 50)")
        r = cli(str(s))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "late"), r.stderr)

    def test_uncaught_exception(self):
        s = self.write("boom.js", "throw new Error('boom!')")
        r = cli(str(s))
        self.assertEqual(r.returncode, 1)
        self.assertIn("boom!", r.stderr)

    def test_esm_script(self):
        s = self.write("m.mjs", "import os from 'node:os'; console.log('esm', typeof os.platform())")
        r = cli(str(s))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "esm string"), r.stderr)

    def test_stdin_script(self):
        r = cli("-", "arg1", input="console.log(process.argv.slice(1))")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "[ 'arg1' ]"), r.stderr)

    def test_missing_script_and_bad_option(self):
        r = cli("definitely_missing.js", cwd=self.tmp)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Cannot find module", r.stderr)
        r = cli("--no-such-option")
        self.assertEqual(r.returncode, 9)


class NpmTests(unittest.TestCase):
    def test_find_npm_cli_env(self):
        tmp = Path(tempfile.mkdtemp(prefix="nb_npm_"))
        try:
            (tmp / "bin").mkdir()
            (tmp / "bin" / "npm-cli.js").write_text("")
            (tmp / "bin" / "npx-cli.js").write_text("")
            old = os.environ.get("NODEBRIDGE_NPM_CLI")
            os.environ["NODEBRIDGE_NPM_CLI"] = str(tmp)
            try:
                self.assertEqual(find_npm_cli("npm"), (tmp / "bin" / "npm-cli.js").resolve())
                self.assertEqual(find_npm_cli("npx"), (tmp / "bin" / "npx-cli.js").resolve())
                os.environ["NODEBRIDGE_NPM_CLI"] = str(tmp / "bin" / "npm-cli.js")
                self.assertEqual(find_npm_cli("npx"), (tmp / "bin" / "npx-cli.js").resolve())
            finally:
                if old is None:
                    os.environ.pop("NODEBRIDGE_NPM_CLI", None)
                else:
                    os.environ["NODEBRIDGE_NPM_CLI"] = old
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_npm_not_found_message(self):
        empty = tempfile.mkdtemp(prefix="nb_nonpm_")
        try:
            r = cli("npm", "--version", env={"PATH": empty, "NODEBRIDGE_NPM_CLI": "",
                                             "NODE_SOURCE_DIR": "", "NODE_DIR": ""})
            # a recorded build-time npm dir may still exist; only check the failure shape
            if r.returncode == 127:
                self.assertIn("NODEBRIDGE_NPM_CLI", r.stderr)
        finally:
            shutil.rmtree(empty, ignore_errors=True)

    @unittest.skipUnless(find_npm_cli("npm"), "npm-cli.js not found (set NODEBRIDGE_NPM_CLI)")
    def test_npm_version(self):
        r = cli("npm", "--version")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout.strip().splitlines()[-1], r"^\d+\.\d+\.\d+")


if __name__ == "__main__":
    unittest.main()
