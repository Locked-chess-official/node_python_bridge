"""Convenience wrapper: build the nodebridge extension in place.

    python compile.py            # == python setup.py build_ext --inplace
    python compile.py --debug    # with debug info

The real build logic lives in setup.py; Node.js lookup in find_node.py.
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

if __name__ == "__main__":
    env = dict(os.environ)
    if "--debug" in sys.argv[1:]:
        env["NODEBRIDGE_DEBUG"] = "1"
    sys.exit(subprocess.call([sys.executable, "setup.py", "build_ext", "--inplace"],
                             cwd=ROOT, env=env))
