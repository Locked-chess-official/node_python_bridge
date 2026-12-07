"""Check a built nodebridge wheel: version-specific tag, one extension, bundled libnode (or none).

    python .github/scripts/check_wheel.py <dist-dir> <libnode-glob | none> [tag-substring]

`none` asserts that NO libnode is bundled (Linux/macOS wheels link the system libnode).
`tag-substring` is a fragment of the wheel tag, e.g. cp310-cp310 or cp314-cp314t.
"""
import fnmatch
import sys
import zipfile
from pathlib import Path

dist, pattern = Path(sys.argv[1]), sys.argv[2]
expect = sys.argv[3] if len(sys.argv) > 3 else None
wheels = sorted(dist.glob("*.whl"))
assert len(wheels) == 1, f"expected one wheel in {dist}, found {wheels}"
whl = wheels[0]
print(whl.name)
assert "-abi3" not in whl.name, f"expected a version-specific wheel, not a stable-ABI tag: {whl.name}"
if expect:
    assert expect in whl.name, f"wheel is not tagged {expect}: {whl.name}"
with zipfile.ZipFile(whl) as z:
    names = z.namelist()
    print("\n".join(names))
    wheel_meta = next(n for n in names if n.endswith(".dist-info/WHEEL"))
    print(z.read(wheel_meta).decode())
mods = [n for n in names if n.startswith("nodebridge/nodebridge.") and n.endswith((".pyd", ".so"))]
assert len(mods) == 1, f"expected exactly one extension module, got {mods}"
assert ".abi3" not in Path(mods[0]).name, f"expected a version-specific module, got {mods[0]}"
assert "nodebridge/__main__.py" in names, "nodebridge/__main__.py missing"
bundled = [n for n in names if fnmatch.fnmatch(n.rsplit("/", 1)[-1], "libnode*")]
if pattern == "none":
    assert not bundled, f"libnode must not be bundled on this platform: {bundled}"
    print("OK (no libnode bundled):", mods[0])
else:
    libs = [n for n in names if fnmatch.fnmatch(n.rsplit("/", 1)[-1], pattern)]
    assert libs, f"no bundled libnode matching {pattern!r} in {whl.name}"
    print("OK:", mods[0], libs)
