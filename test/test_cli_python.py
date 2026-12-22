"""python commands started by `python -m nodebridge ...` use the interpreter running the CLI.

    python -m unittest discover -s test -p test_cli_python.py -v
"""
import json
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

import nodebridge  # noqa: E402
from nodebridge import __main__ as nbmain  # noqa: E402

IS_WIN = sys.platform == "win32"
ROOT = HERE.parent


def norm(p):
    return os.path.normcase(os.path.realpath(p)) if p else p


def other_python() -> str | None:
    """A different python installation on this machine, if any."""
    me = norm(sys.executable)
    names = ["python.exe"] if IS_WIN else ["python3", "python"]
    for d in os.environ.get("PATH", "").split(os.pathsep):
        for n in names:
            c = Path(d) / n if d else None
            if c and c.is_file() and norm(c) != me and "WindowsApps" not in str(c) \
                    and "nodebridge-python-shims" not in str(c):
                return str(c)
    return None


class PinPythonUnitTest(unittest.TestCase):
    def setUp(self):
        self.saved = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)

    def test_current_python_is_sys_executable(self):
        self.assertEqual(norm(nbmain.current_python()), norm(sys.executable))

    def test_env_vars_point_to_current_python_and_shim_first_on_path(self):
        os.environ["PYTHON"] = "poison-python"
        os.environ["npm_config_python"] = "poison-python"
        os.environ["NODE_GYP_FORCE_PYTHON"] = "poison-python"
        got = nbmain.pin_python()
        self.assertEqual(norm(got), norm(sys.executable))
        self.assertEqual(norm(os.environ["PYTHON"]), norm(sys.executable))
        self.assertEqual(norm(os.environ["NODE_GYP_FORCE_PYTHON"]), norm(sys.executable))
        self.assertNotIn("npm_config_python", {k.lower() for k in os.environ})
        first = Path(os.environ["PATH"].split(os.pathsep)[0])
        self.assertEqual(first.parent.name, "nodebridge-python-shims")
        names = ["python.exe", "python3.exe", "py.exe"] if IS_WIN else ["python", "python3"]
        for n in names:
            self.assertTrue((first / n).is_file(), n)

    def test_shim_runs_current_python(self):
        nbmain.pin_python()
        first = Path(os.environ["PATH"].split(os.pathsep)[0])
        shim = first / ("python.exe" if IS_WIN else "python")
        r = subprocess.run([str(shim), "-c", "import sys; print(sys.executable)"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(norm(r.stdout.strip()), norm(sys.executable))
        if IS_WIN:
            r = subprocess.run([str(first / "py.exe"), "-3", "-c", "import sys; print(sys.executable)"],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(norm(r.stdout.strip()), norm(sys.executable), r.stderr)


@unittest.skipUnless(nbmain.find_npm_cli("npm") or not IS_WIN, "npm-cli.js not found")
class CliPythonEndToEndTest(unittest.TestCase):
    """Scripts run by the CLI, npm lifecycle scripts and node-gyp see the current python even if
    another python is first on PATH and PYTHON / npm_config_python name it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nb_clipy_"))
        self.poison = self.tmp / "poison dir"
        self.poison.mkdir()
        self.other = other_python()
        # fake pythons that only report POISON (plus the other real python if there is one)
        if IS_WIN:
            for n in ("python.bat", "python3.bat", "py.bat"):
                (self.poison / n).write_text("@echo off\r\necho POISON\r\n")
            for n in ("python.exe", "python3.exe", "py.exe"):
                if self.other:
                    shutil.copy2(self.other, self.poison / n)
        else:
            for n in ("python", "python3"):
                p = self.poison / n
                p.write_text("#!/bin/sh\necho POISON\n")
                p.chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self):
        env = load_nodebridge.subprocess_env()
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PATH"] = str(self.poison) + os.pathsep + env.get("PATH", "")
        if self.other:
            env["PYTHON"] = self.other
            env["npm_config_python"] = self.other
        env["npm_config_cache"] = str(self.tmp / "npm-cache")
        return env

    def run_cli(self, cwd, *args):
        return subprocess.run([sys.executable, "-m", "nodebridge", *args], cwd=cwd, env=self.env(),
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=900)

    def test_script_child_process_uses_current_python(self):
        js = self.tmp / "probe.js"
        js.write_text(textwrap.dedent("""
            const { spawnSync, execSync } = require('child_process');
            const q = 'import sys;print(sys.executable)';
            const out = {};
            for (const c of ['python', 'python3', 'py']) {
              if (process.platform !== 'win32' && c === 'py') continue;
              const r = spawnSync(c, c === 'py' ? ['-3', '-c', q] : ['-c', q], { encoding: 'utf8' });
              out[c] = (r.stdout || '').trim() || ('ERR ' + (r.error && r.error.code));
            }
            out.shell = execSync('python -c "import sys;print(sys.executable)"', { encoding: 'utf8' }).trim();
            out.PYTHON = process.env.PYTHON;
            console.log(JSON.stringify(out));
        """), encoding="utf-8")
        r = self.run_cli(self.tmp, str(js))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = json.loads(r.stdout.strip().splitlines()[-1])
        for k, v in d.items():
            self.assertEqual(norm(v), norm(sys.executable), f"{k}: {d}")

    @unittest.skipUnless(nbmain.find_npm_cli("npm"), "npm-cli.js not found")
    @unittest.skipUnless(not IS_WIN or nodebridge.node_exe(), "no real node.exe")
    def test_npm_lifecycle_and_node_gyp_use_current_python(self):
        proj = self.tmp / "proj"
        proj.mkdir()
        (proj / "probe.js").write_text(textwrap.dedent("""
            const { spawnSync } = require('child_process');
            const fs = require('fs');
            const q = 'import sys;print(sys.executable)';
            const out = {};
            for (const c of ['python', 'python3', 'py']) {
              if (process.platform !== 'win32' && c === 'py') continue;
              const r = spawnSync(c, c === 'py' ? ['-3', '-c', q] : ['-c', q], { encoding: 'utf8' });
              out[c] = (r.stdout || '').trim() || ('ERR ' + (r.error && r.error.code));
            }
            fs.writeFileSync('lifecycle.json', JSON.stringify(out));
        """), encoding="utf-8")
        (proj / "package.json").write_text(json.dumps({
            "name": "nb-cli-python", "version": "1.0.0",
            "scripts": {"install": "node probe.js && node-gyp rebuild --loglevel verbose"}}),
            encoding="utf-8")
        (proj / "binding.gyp").write_text('{ "targets": [ { "target_name": "hello", '
                                          '"sources": [ "hello.c" ] } ] }', encoding="utf-8")
        (proj / "hello.c").write_text(textwrap.dedent("""
            #include <node_api.h>
            NAPI_MODULE_INIT() { return exports; }
        """), encoding="utf-8")
        r = self.run_cli(proj, "npm", "install", "--foreground-scripts")
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertNotIn("POISON", out)
        self.assertNotIn('Unknown env config "python"', out)
        d = json.loads((proj / "lifecycle.json").read_text(encoding="utf-8"))
        for k, v in d.items():
            self.assertEqual(norm(v), norm(sys.executable), f"lifecycle {k}: {d}")
        used = [ln for ln in out.splitlines() if "using Python version" in ln]
        self.assertTrue(used, out)
        self.assertIn(norm(sys.executable), norm(used[0].split("found at", 1)[1].strip().strip('"')))
        self.assertTrue((proj / "build" / "Release" / "hello.node").is_file(), out)


if __name__ == "__main__":
    unittest.main()
