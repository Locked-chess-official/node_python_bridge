"""Check a built nodebridge wheel: version-specific tag, one extension, bundled libnode (or none).

    python .github/scripts/check_wheel.py <dist-dir> <libnode-glob | none> [tag-substring]
                                          [--platform win_amd64|win32|win_arm64] [--node-sdk]
                                          [--require-node-exe]

`none` asserts that NO libnode is bundled (Linux/macOS wheels link the system libnode).
`tag-substring` is a fragment of the wheel tag, e.g. cp310-cp310 or cp314-cp314t.
--platform   the wheel file name must end with "-<platform>.whl".
--node-sdk   assert the bundled Node.js SDK: nodebridge/node/include/node/node.h,
             nodebridge/node/Release/node.lib and nodebridge/node/node_modules/npm/bin/npm-cli.js.
             If the wheel has a node.exe it must be exactly nodebridge/node.exe (next to
             nodebridge/libnode.dll, not renamed / moved by a repair tool).
--require-node-exe  fail unless nodebridge/node.exe is bundled (libnode trees from
             windows_node_build releases that contain out/Release/node.exe).
For Windows wheels the bundled libnode must be exactly `nodebridge/libnode.dll` (never renamed or
moved into a *.libs directory by a wheel repair tool).
"""
import argparse
import fnmatch
import zipfile
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("dist")
ap.add_argument("pattern")
ap.add_argument("expect", nargs="?")
ap.add_argument("--platform", choices=["win_amd64", "win32", "win_arm64"])
ap.add_argument("--node-sdk", action="store_true")
ap.add_argument("--require-node-exe", action="store_true")
a = ap.parse_args()

dist, pattern, expect = Path(a.dist), a.pattern, a.expect
wheels = sorted(dist.glob("*.whl"))
assert len(wheels) == 1, f"expected one wheel in {dist}, found {wheels}"
whl = wheels[0]
print(whl.name)
assert "-abi3" not in whl.name, f"expected a version-specific wheel, not a stable-ABI tag: {whl.name}"
if expect:
    assert expect in whl.name, f"wheel is not tagged {expect}: {whl.name}"
if a.platform:
    assert whl.name.endswith(f"-{a.platform}.whl"), f"wheel is not for {a.platform}: {whl.name}"
with zipfile.ZipFile(whl) as z:
    names = z.namelist()
    top = {}
    for n in names:
        parts = n.split("/")
        key = "/".join(parts[:2]) if parts[0] == "nodebridge" and len(parts) > 2 else parts[0]
        top.setdefault(key, [0, 0])
        top[key][0] += 1
        top[key][1] += z.getinfo(n).compress_size
    print(f"{len(names)} files, {whl.stat().st_size / 1048576:.1f} MiB compressed")
    for k, (cnt, size) in sorted(top.items()):
        print(f"  {k:<40} files={cnt:<6} compressed={size / 1048576:.1f} MiB")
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
    if a.platform or whl.name.endswith(("-win_amd64.whl", "-win32.whl", "-win_arm64.whl")):
        renamed = [n for n in bundled if n != "nodebridge/libnode.dll"]
        assert "nodebridge/libnode.dll" in names, f"nodebridge/libnode.dll missing: {bundled}"
        assert not renamed, f"libnode must keep its exact name/location nodebridge/libnode.dll: {renamed}"
        libsdir = [n for n in names if n.split("/")[0].endswith(".libs")]
        assert not any("libnode" in n for n in libsdir), f"libnode found in a .libs dir: {libsdir}"
    print("OK:", mods[0], libs)

if a.node_sdk:
    required = [
        "nodebridge/node/include/node/node.h",
        "nodebridge/node/include/node/v8.h",
        "nodebridge/node/include/node/uv.h",
        "nodebridge/node/include/node/node_version.h",
        "nodebridge/node/include/node/config.gypi",
        "nodebridge/node/Release/node.lib",
        "nodebridge/node/node_modules/npm/bin/npm-cli.js",
        "nodebridge/node/node_modules/npm/bin/npx-cli.js",
    ]
    missing = [r for r in required if r not in names]
    assert not missing, f"bundled Node SDK incomplete, missing: {missing}"
    junk = [n for n in names if n.startswith(("nodebridge/node/node_modules/npm/test/",
                                              "nodebridge/node/node_modules/npm/docs/",
                                              "nodebridge/node/node_modules/npm/man/"))]
    assert not junk, f"npm tests/docs should not be bundled: {junk[:5]}"
    print("OK: Node SDK bundled (include/node, Release/node.lib, npm/npx)")

if a.node_sdk or a.require_node_exe:
    exes = [n for n in names if n.lower().endswith("node.exe")]
    stray = [n for n in exes if n != "nodebridge/node.exe"]
    assert not stray, f"node.exe must be exactly nodebridge/node.exe (next to libnode.dll): {stray}"
    if "nodebridge/node.exe" in names:
        assert "nodebridge/libnode.dll" in names, "nodebridge/node.exe needs nodebridge/libnode.dll beside it"
        print("OK: nodebridge/node.exe bundled next to nodebridge/libnode.dll")
    elif a.require_node_exe:
        raise AssertionError("nodebridge/node.exe missing (--require-node-exe)")
    else:
        print("note: no nodebridge/node.exe (libnode release without node.exe)")
