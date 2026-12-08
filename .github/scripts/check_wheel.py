"""Check a built nodebridge wheel: version-specific tag, one extension, bundled libnode (or none).

    python .github/scripts/check_wheel.py <dist-dir> <libnode-glob | none> [tag-substring]
                                          [--platform win_amd64|win32|win_arm64] [--node-sdk]
                                          [--require-node-exe] [--require-node-dll]

`none` asserts that NO libnode is bundled (Linux/macOS wheels link the system libnode).
`tag-substring` is a fragment of the wheel tag, e.g. cp310-cp310 or cp314-cp314t.
--platform   the wheel file name must end with "-<platform>.whl".
--node-sdk   assert the bundled Node.js SDK: nodebridge/node/include/node/node.h,
             nodebridge/node/Release/node.lib and nodebridge/node/node_modules/npm/bin/npm-cli.js.
             If the wheel has a node.exe it must be exactly nodebridge/node.exe (next to
             nodebridge/libnode.dll, not renamed / moved by a repair tool).
--require-node-exe  fail unless nodebridge/node.exe is bundled (libnode trees from
             windows_node_build releases that contain out/Release/node.exe).
--require-node-dll  fail unless nodebridge/node.dll (the export-forwarder to libnode.dll that cmake-js
             addons such as zeromq need) is bundled. Whenever a node.dll is present it must be exactly
             nodebridge/node.dll next to nodebridge/libnode.dll, import nothing, have the machine type
             of libnode.dll and forward every export of libnode.dll to `libnode.<same name>`.
             The extension module must import node.dll (not libnode.dll directly) and
             _node_runtime.LINKS_NODE_DLL must be true.
For Windows wheels the bundled libnode must be exactly `nodebridge/libnode.dll` (never renamed or
moved into a *.libs directory by a wheel repair tool).
"""
import argparse
import ast
import re
import sys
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
ap.add_argument("--require-node-dll", action="store_true")
ap.add_argument("--vcruntime", action="store_true",
                help="assert the mangled VC runtime (msvcp140-<hash>.dll ...) is bundled in nodebridge/")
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

    # _node_runtime.py of a bundled wheel must not leak build-machine paths (CI temp dirs, fetched
    # libnode trees). Link/dev builds may record local paths, so this applies to bundled wheels.
    if "nodebridge/_node_runtime.py" in names:
        with zipfile.ZipFile(whl) as z2:
            rt_text = z2.read("nodebridge/_node_runtime.py").decode("utf-8")
        consts = {}
        for node in ast.parse(rt_text).body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                try:
                    consts[node.targets[0].id] = ast.literal_eval(node.value)
                except ValueError:
                    pass
        if consts.get("BUNDLED"):
            bad = []
            for frag in ("runneradmin", "libnode-prebuilt", "build-via-sdist", "AppData"):
                if frag in rt_text:
                    bad.append(f"contains {frag!r}")
            for k, v in consts.items():
                for x in (v if isinstance(v, (list, tuple)) else [v]):
                    if isinstance(x, str) and (re.match(r"^[A-Za-z]:[\\/]", x) or x.startswith("/")):
                        bad.append(f"{k} = {x!r}")
            assert not bad, "bundled wheel: nodebridge/_node_runtime.py records build paths: " + "; ".join(bad)
            print("OK: _node_runtime.py has no build-machine paths (bundled)")
        else:
            print("note: _node_runtime.py is from a link/dev build (paths allowed)")

# VC runtime bundled at build time under mangled names (tools/vcruntime_bundle.py):
#   * nodebridge/ contains msvcp140-<hash>.dll (and the vcruntime140* it needs, mangled too)
#   * no unmangled msvcp140*/vcruntime140* anywhere in the wheel, no nodebridge.libs
#   * libnode.dll, node.exe and the extension import only the mangled names
#   * the mangled VC runtime file version is >= 14.40 (not an old JDK / VS2015 copy)
#   * VCRUNTIME_DLLS in _node_runtime.py matches the files, no build paths
if a.vcruntime:
    import tempfile
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
    import vcruntime_bundle as vcb  # noqa: E402

    win_wheel = whl.name.endswith(("-win_amd64.whl", "-win32.whl", "-win_arm64.whl"))
    assert win_wheel or a.platform, f"--vcruntime only applies to Windows wheels: {whl.name}"
    all_dlls = [n for n in names if n.lower().endswith(".dll")]
    unmangled = [n for n in all_dlls if vcb.is_vc_runtime(n.rsplit("/", 1)[-1])]
    assert not unmangled, f"unmangled VC runtime DLL(s) in the wheel: {unmangled}"
    libs_dirs = sorted({n.split("/")[0] for n in names if n.split("/")[0].endswith(".libs")})
    assert not libs_dirs, f"wheel repair created a .libs directory: {libs_dirs}"
    mangled = [n for n in all_dlls if vcb.MANGLED_RE.match(n.rsplit("/", 1)[-1])]
    misplaced = [n for n in mangled if n.count("/") != 1 or not n.startswith("nodebridge/")]
    assert not misplaced, f"mangled VC runtime DLLs must be in nodebridge/: {misplaced}"
    mangled_names_ = {n.rsplit("/", 1)[-1] for n in mangled}
    assert any(m.lower().startswith("msvcp140-") for m in mangled_names_), \
        f"no mangled msvcp140-<hash>.dll in nodebridge/: {sorted(mangled_names_)}"
    assert "nodebridge/libnode.dll" in names, "nodebridge/libnode.dll missing / renamed"

    rt_consts = {}
    with zipfile.ZipFile(whl) as z3:
        if "nodebridge/_node_runtime.py" in names:
            for node in ast.parse(z3.read("nodebridge/_node_runtime.py").decode("utf-8")).body:
                if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    try:
                        rt_consts[node.targets[0].id] = ast.literal_eval(node.value)
                    except ValueError:
                        pass
        recorded = rt_consts.get("VCRUNTIME_DLLS")
        assert recorded is not None, "_node_runtime.py has no VCRUNTIME_DLLS"
        assert sorted(recorded) == sorted(mangled_names_), \
            f"VCRUNTIME_DLLS {recorded} != mangled VC runtime DLLs in the wheel {sorted(mangled_names_)}"
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            targets = ["nodebridge/libnode.dll"] + mods + \
                (["nodebridge/node.exe"] if "nodebridge/node.exe" in names else []) + mangled
            for n in targets:
                (tdp / n.rsplit("/", 1)[-1]).write_bytes(z3.read(n))
            problems = []
            for n in targets:
                base = n.rsplit("/", 1)[-1]
                imps = vcb.pe_imports(tdp / base)
                plain = sorted(d for d in imps if vcb.is_vc_runtime(d))
                if plain:
                    problems.append(f"{base} imports unmangled {plain}")
                dangling = sorted(d for d in imps if vcb.MANGLED_RE.match(d) and d not in mangled_names_)
                if dangling:
                    problems.append(f"{base} imports missing {dangling}")
            assert not problems, "; ".join(problems)
            for n in mangled:
                base = n.rsplit("/", 1)[-1]
                ver = vcb.pe_file_version(tdp / base)
                assert ver is not None, f"cannot read file version of {base}"
                assert ver[:2] >= (14, 40), f"{base} file version {'.'.join(map(str, ver))} < 14.40"
                print(f"  {base}: file version {'.'.join(map(str, ver))}")
    print("OK: mangled VC runtime bundled in nodebridge/:", ", ".join(sorted(mangled_names_)))

# node.dll: generated at build time from the bundled libnode.dll (tools/node_dll.py)
if a.require_node_dll or any(n.rsplit("/", 1)[-1].lower() == "node.dll" for n in names):
    import tempfile
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
    import node_dll as nd  # noqa: E402

    stray = [n for n in names if re.fullmatch(r"node(-[0-9a-f]+)?\.dll", n.rsplit("/", 1)[-1], re.I)
             and n != "nodebridge/node.dll"]
    assert not stray, f"node.dll must be exactly nodebridge/node.dll (next to libnode.dll): {stray}"
    if "nodebridge/node.dll" not in names:
        raise AssertionError("nodebridge/node.dll missing (--require-node-dll)")
    assert "nodebridge/libnode.dll" in names, "nodebridge/node.dll needs nodebridge/libnode.dll beside it"
    with zipfile.ZipFile(whl) as z4, tempfile.TemporaryDirectory() as td:
        (Path(td) / "node.dll").write_bytes(z4.read("nodebridge/node.dll"))
        (Path(td) / "libnode.dll").write_bytes(z4.read("nodebridge/libnode.dll"))
        problems = nd.node_dll_problems(Path(td) / "node.dll", Path(td) / "libnode.dll",
                                        {"win_amd64": "x64", "win32": "x86", "win_arm64": "arm64"}.get(
                                            next((p for p in ("win_amd64", "win32", "win_arm64")
                                                  if whl.name.endswith(f"-{p}.whl")), ""), None))
        assert not problems, "invalid nodebridge/node.dll: " + "; ".join(problems)
        info = nd.PEInfo(Path(td) / "node.dll")
        has_flag = None
        if "nodebridge/_node_runtime.py" in names:
            for node in ast.parse(z4.read("nodebridge/_node_runtime.py").decode("utf-8")).body:
                if isinstance(node, ast.Assign) and len(node.targets) == 1 and \
                        getattr(node.targets[0], "id", None) == "HAS_NODE_DLL":
                    has_flag = ast.literal_eval(node.value)
        assert has_flag is True, f"_node_runtime.HAS_NODE_DLL is {has_flag!r} but nodebridge/node.dll is bundled"
        links_flag = None
        for node in ast.parse(z4.read("nodebridge/_node_runtime.py").decode("utf-8")).body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and \
                    getattr(node.targets[0], "id", None) == "LINKS_NODE_DLL":
                links_flag = ast.literal_eval(node.value)
        import vcruntime_bundle as vcb_  # noqa: E402
        (Path(td) / "ext.pyd").write_bytes(z4.read(mods[0]))
        pyd_imports = {d.lower() for d in vcb_.pe_imports(Path(td) / "ext.pyd")}
        links_node = "node.dll" in pyd_imports
        assert links_node == bool(links_flag), \
            f"extension imports node.dll = {links_node} but _node_runtime.LINKS_NODE_DLL = {links_flag!r}"
        if a.require_node_dll:
            assert links_node, f"{mods[0]} must import node.dll (linked against the node.dll import library); imports: {sorted(pyd_imports)}"
        assert not (links_node and "libnode.dll" in pyd_imports), \
            f"{mods[0]} imports both node.dll and libnode.dll: {sorted(pyd_imports)}"
    print(f"OK: nodebridge/node.dll bundled: {len(info.exports)} exports, all forwarders to libnode.<name>, "
          f"{info.arch}, no imports; the extension imports "
          f"{'node.dll' if links_node else 'libnode.dll (run-time preload fallback)'}")
