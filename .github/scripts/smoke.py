"""Smoke test for an installed nodebridge (run outside the checkout)."""
import subprocess
import sys

import nodebridge

print(sys.version)
print("nodebridge:", nodebridge.__file__)
print("node:", nodebridge.node_version())
print("extension:", getattr(nodebridge, "nodebridge", None))
with nodebridge.NodeInterpreter() as js:
    assert js.run("1 + 2") == 3
    js.run("var counter = 1")
    js.run("counter += 1")
    assert js["counter"] == 2
    assert js.run("import os from 'node:os'; os.platform()") == js.run("process.platform")
out = subprocess.run([sys.executable, "-m", "nodebridge", "-p", "process.argv.length + 41"],
                     capture_output=True, text=True, check=True).stdout.strip()
assert out == "42", out
print("SMOKE OK")
