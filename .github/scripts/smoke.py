"""Smoke test for an installed nodebridge (run outside the checkout)."""
import os
import subprocess
import sys

import nodebridge

print(sys.version)
print("nodebridge:", nodebridge.__file__)
print("node:", nodebridge.node_version())
core = nodebridge.nodebridge
print("stable ABI: Py_LIMITED_API=%#x layout=%s" % (core._LIMITED_API, core._LAYOUT))
expect = os.environ.get("NODEBRIDGE_EXPECT_LIMITED")      # e.g. 0x030C0000: which wheel pip chose
if expect:
    assert core._LIMITED_API == int(expect, 16), (hex(core._LIMITED_API), expect)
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
