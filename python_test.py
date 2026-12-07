"""Quick demo of the Python -> Node.js bridge (build first: python compile.py)."""
import sys
from pathlib import Path

try:
    import nodebridge
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
    import nodebridge  # noqa: E402

a = nodebridge.NodeInterpreter()
b = nodebridge.NodeInterpreter()

a.run("var x = 1; function test(v) { return v * 2; }")
b.run("var x = 'interpreter b'")
print("a.x =", a.run("x"), "| b.x =", b.run("x"))           # isolated
a.run("x = test(x) + 40")
print("a.x after second run =", a["x"])                      # shared within a

print(a.run("import os from 'node:os'; import { sep } from 'node:path'; `${os.platform()} sep=${sep}`"))
print(a.run("const { version } = await import('node:process'); version"))
print("node", nodebridge.NODE_VERSION)
