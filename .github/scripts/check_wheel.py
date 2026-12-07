"""Check a built nodebridge wheel: stable-ABI tag, one extension module, bundled libnode (or none).

    python .github/scripts/check_wheel.py <dist-dir> <libnode-glob | none> [abi3 | abi3t]

`none` asserts that NO libnode is bundled (Linux/macOS wheels link the system libnode).
Tags: abi3 / abi3-310 (default): cp310-abi3; abi3-312: cp312-abi3; abi3t: cp315-abi3.abi3t
(or the single cp315-abi3t) and (POSIX) nodebridge.abi3t*.so.
"""
import fnmatch
import sys
import zipfile
from pathlib import Path

dist, pattern = Path(sys.argv[1]), sys.argv[2]
abi = sys.argv[3] if len(sys.argv) > 3 else "abi3"
expected_tag = {"abi3": "-cp310-abi3-", "abi3-310": "-cp310-abi3-", "abi3-312": "-cp312-abi3-",
                "abi3t": "-cp315-abi3.abi3t-"}[abi]
wheels = sorted(dist.glob("*.whl"))
assert len(wheels) == 1, f"expected one wheel in {dist}, found {wheels}"
whl = wheels[0]
print(whl.name)
assert expected_tag in whl.name or (abi == "abi3t" and "-cp315-abi3t-" in whl.name), f"wheel is not tagged {expected_tag.strip('-')}: {whl.name}"
with zipfile.ZipFile(whl) as z:
    names = z.namelist()
    print("\n".join(names))
    wheel_meta = next(n for n in names if n.endswith(".dist-info/WHEEL"))
    print(z.read(wheel_meta).decode())
mods = [n for n in names if n.startswith("nodebridge/nodebridge.") and n.endswith((".pyd", ".so"))]
assert len(mods) == 1, f"expected exactly one extension module, got {mods}"
assert ".cp3" not in mods[0] and ".cpython-3" not in mods[0], f"not an abi3 module: {mods[0]}"
if abi == "abi3t" and mods[0].endswith(".so"):
    assert ".abi3t" in mods[0], f"abi3t wheel must ship nodebridge.abi3t*.so (3.15t only loads that): {mods[0]}"
assert "nodebridge/__main__.py" in names, "nodebridge/__main__.py missing"
bundled = [n for n in names if fnmatch.fnmatch(n.rsplit("/", 1)[-1], "libnode*")]
if pattern == "none":
    assert not bundled, f"libnode must not be bundled on this platform: {bundled}"
    print("OK (no libnode bundled):", mods[0])
else:
    libs = [n for n in names if fnmatch.fnmatch(n.rsplit("/", 1)[-1], pattern)]
    assert libs, f"no bundled libnode matching {pattern!r} in {whl.name}"
    print("OK:", mods[0], libs)
