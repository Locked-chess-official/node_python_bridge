"""Bundle the Microsoft Visual C++ runtime DLLs that the bundled binaries import, under
mangled (content-hash) names, and rewrite the import tables to use the mangled names.

Used by setup.py for bundled Windows builds (NODEBRIDGE_BUNDLE_RUNTIME=1). Build-time helper,
shipped in the sdist only.

- Which DLLs: the closure of VC runtime imports (msvcp140*, vcruntime140*, concrt140,
  vccorlib140) of nodebridge/libnode.dll, the nodebridge extension (.pyd) and nodebridge/node.exe.
- Where from: NODEBRIDGE_VCRUNTIME_DIR, else %VCToolsRedistDir%\\<arch>\\Microsoft.VC14*.CRT,
  else vswhere -> <VS>\\VC\\Redist\\MSVC\\<latest>\\<arch>\\Microsoft.VC14*.CRT. Never PATH.
- Mangling: <root>-<sha256[:32]>.dll, the delvewheel scheme (hash of the file plus the hashes of
  its mangled dependencies). The copies are patched too, so e.g. msvcp140-<h>.dll imports
  vcruntime140-<h2>.dll.
- Import-table rewrite: delvewheel._dll_utils.replace_needed (delvewheel 1.x).
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import subprocess
from pathlib import Path

VC_RUNTIME_RE = re.compile(
    r"^(msvcp140|msvcp140_\w+|vcruntime140|vcruntime140_\w+|concrt140|vccorlib140)\.dll$", re.I)
MANGLED_RE = re.compile(
    r"^(msvcp140|msvcp140_\w+|vcruntime140|vcruntime140_\w+|concrt140|vccorlib140)-[0-9a-f]{32}\.dll$",
    re.I)
DELVEWHEEL_SPEC = "delvewheel>=1.3,<2"
OVERRIDE_ENV = "NODEBRIDGE_VCRUNTIME_DIR"
DISABLE_ENV = "NODEBRIDGE_BUNDLE_VCRUNTIME"


class VCRuntimeError(RuntimeError):
    pass


def enabled() -> bool:
    return os.environ.get(DISABLE_ENV, "").strip().lower() not in ("0", "false", "no", "off")


# ---------------------------------------------------------------------------
# PE imports (no pefile dependency)
# ---------------------------------------------------------------------------
def pe_imports(path: str | Path) -> set[str]:
    """Direct + delay-load imported DLL names (original case)."""
    import struct
    data = Path(path).read_bytes()
    if data[:2] != b"MZ":
        return set()
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        return set()
    nsec = struct.unpack_from("<H", data, pe + 6)[0]
    opt_size = struct.unpack_from("<H", data, pe + 20)[0]
    opt = pe + 24
    magic = struct.unpack_from("<H", data, opt)[0]
    dd = opt + (112 if magic == 0x20B else 96)
    sections = []
    sec = opt + opt_size
    for i in range(nsec):
        vsize, va, rawsize, rawptr = struct.unpack_from("<IIII", data, sec + i * 40 + 8)
        sections.append((va, max(vsize, rawsize), rawptr))

    def off(rva):
        for va, size, raw in sections:
            if va <= rva < va + size:
                return raw + (rva - va)
        return None

    def cstr(o):
        end = data.index(b"\0", o)
        return data[o:end].decode("ascii", "replace")

    names: set[str] = set()
    imp_rva = struct.unpack_from("<II", data, dd + 8)[0]
    if imp_rva:
        o = off(imp_rva)
        while o is not None and o + 20 <= len(data):
            fields = struct.unpack_from("<IIIII", data, o)
            if not any(fields):
                break
            no = off(fields[3])
            if no is not None:
                names.add(cstr(no))
            o += 20
    delay_rva = struct.unpack_from("<II", data, dd + 13 * 8)[0]
    if delay_rva:
        o = off(delay_rva)
        while o is not None and o + 32 <= len(data):
            fields = struct.unpack_from("<IIIIIIII", data, o)
            if not any(fields):
                break
            no = off(fields[1])
            if no is not None:
                names.add(cstr(no))
            o += 32
    return names


def is_vc_runtime(name: str) -> bool:
    return bool(VC_RUNTIME_RE.match(name))


# ---------------------------------------------------------------------------
# Redist discovery
# ---------------------------------------------------------------------------
def _crt_dirs(base: Path, arch: str) -> list[Path]:
    """Microsoft.VC14*.CRT directories for arch under base (base may itself be a CRT dir)."""
    out: list[Path] = []
    if not base.is_dir():
        return out
    if base.name.lower().startswith("microsoft.vc") and base.name.lower().endswith(".crt"):
        return [base]
    cands = [base / arch]
    cands += sorted(base.glob(f"*/{arch}"))          # <version>/<arch>
    cands += sorted(base.glob(f"*/*/{arch}"))        # MSVC/<version>/<arch>
    for c in cands:
        if c.is_dir() and "onecore" not in (x.lower() for x in c.parts):
            out += sorted(p for p in c.glob("Microsoft.VC*.CRT") if p.is_dir())
    return out


def _version_key(crt: Path) -> tuple:
    for part in crt.parts[::-1]:
        m = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?", part)
        if m:
            return tuple(int(x or 0) for x in m.groups())
    return (0, 0, 0)


def _vswhere_installations() -> list[Path]:
    exe = shutil.which("vswhere")
    if not exe:
        for pf in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
            if pf and (Path(pf) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe").is_file():
                exe = str(Path(pf) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe")
                break
    if not exe:
        return []
    try:
        out = subprocess.check_output(
            [exe, "-products", "*", "-prerelease", "-property", "installationPath"],
            stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    return [Path(line.strip()) for line in out.decode("utf-8", "replace").splitlines() if line.strip()]


def find_redist_crt(arch: str) -> tuple[Path | None, list[str]]:
    """(CRT directory, searched descriptions)."""
    searched: list[str] = []
    override = os.environ.get(OVERRIDE_ENV)
    if override:
        p = Path(override)
        searched.append(f"{OVERRIDE_ENV}={override}")
        dirs = _crt_dirs(p, arch)
        if not dirs and p.is_dir() and (p / "msvcp140.dll").is_file():
            dirs = [p]
        if dirs:
            return max(dirs, key=_version_key), searched
        raise VCRuntimeError(
            f"{OVERRIDE_ENV}={override} does not contain the {arch} VC runtime "
            f"(expected msvcp140.dll or <{arch}>\\Microsoft.VC14x.CRT\\msvcp140.dll)")
    vct = os.environ.get("VCToolsRedistDir")
    if vct:
        searched.append(f"VCToolsRedistDir={vct}")
        dirs = _crt_dirs(Path(vct), arch)
        if dirs:
            return max(dirs, key=_version_key), searched
    found: list[Path] = []
    for inst in _vswhere_installations():
        base = inst / "VC" / "Redist" / "MSVC"
        searched.append(str(base))
        found += _crt_dirs(base, arch)
    if found:
        return max(found, key=_version_key), searched
    return None, searched


# ---------------------------------------------------------------------------
# Mangling
# ---------------------------------------------------------------------------
def _delvewheel_replace_needed():
    try:
        from delvewheel import _dll_utils  # type: ignore
        fn = _dll_utils.replace_needed
    except (ImportError, AttributeError) as e:
        raise VCRuntimeError(
            "Bundling the VC runtime needs delvewheel to rewrite PE import tables "
            f"({DELVEWHEEL_SPEC}; delvewheel._dll_utils.replace_needed): {e!r}. Install it in the "
            f"build environment (add it to [build-system] requires), or set {DISABLE_ENV}=0 to skip "
            "bundling the VC runtime.") from e
    try:
        from delvewheel import _version
        ver = getattr(_version, "__version__", "")
        major = int(ver.split(".")[0])
        if major != 1:
            print(f"[nodebridge] warning: delvewheel {ver} is outside {DELVEWHEEL_SPEC}")
    except Exception:  # noqa: BLE001
        pass
    return fn


def _sha256_hex(path: Path, start: list[str] = ()) -> str:
    """delvewheel's _hashfile: sha256 over start items (NUL-separated) + file, first 32 hex chars."""
    h = hashlib.sha256()
    for s in start:
        h.update(s.encode())
        h.update(b"\x00")
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:32]


def mangled_names(sources: dict[str, Path]) -> dict[str, str]:
    """lowercase original name -> mangled file name (delvewheel scheme)."""
    deps = {n: sorted(d.lower() for d in pe_imports(p) if d.lower() in sources)
            for n, p in sources.items()}
    hashes: dict[str, str] = {}

    def h(n):
        if n not in hashes:
            hashes[n] = _sha256_hex(sources[n], [h(d) for d in deps[n]])
        return hashes[n]

    out = {}
    for n, p in sources.items():
        root, ext = os.path.splitext(p.name)
        out[n] = f"{root}-{h(n)}{ext}"
    return out


def bundle_vcruntime(dest_dir: Path, arch: str, binaries: list[Path] | None = None) -> list[str]:
    """Copy + mangle the VC runtime into dest_dir and patch the binaries. Returns mangled names.

    binaries: files in dest_dir whose imports are rewritten (default: libnode.dll, node.exe and
    nodebridge*.pyd found in dest_dir). Idempotent when the redist is unchanged: imports that are
    already the current mangled names are kept. If the binaries import mangled names from a
    different redist version, the build fails (rebuild from clean binaries).
    """
    dest_dir = Path(dest_dir)
    if binaries is None:
        binaries = [dest_dir / "libnode.dll", dest_dir / "node.exe"] + sorted(dest_dir.glob("nodebridge*.pyd"))
    binaries = [b for b in binaries if b.is_file()]
    crt, searched = find_redist_crt(arch)
    if crt is None:
        raise VCRuntimeError(
            f"No Visual C++ redistributable directory found for {arch} (searched: "
            f"{', '.join(searched) or 'VCToolsRedistDir, vswhere'}). Install the VS C++ redistributable "
            f"components, set {OVERRIDE_ENV} to the CRT directory, or set {DISABLE_ENV}=0 to build "
            "without bundling the VC runtime.")
    replace_needed = _delvewheel_replace_needed()

    bin_imports = {b: pe_imports(b) for b in binaries}
    crt_files = {p.name.lower(): p for p in crt.glob("*.dll") if is_vc_runtime(p.name)}
    all_names = mangled_names(crt_files)                     # original lower -> mangled
    mangled_to_orig = {v.lower(): k for k, v in all_names.items()}

    seeds: set[str] = set()
    stale: set[str] = set()
    for imports in bin_imports.values():
        for d in imports:
            low = d.lower()
            if is_vc_runtime(d):
                seeds.add(low)
            elif MANGLED_RE.match(d):
                if low in mangled_to_orig:
                    seeds.add(mangled_to_orig[low])
                else:
                    stale.add(d)
    if stale:
        raise VCRuntimeError(
            "bundled binaries import mangled VC runtime DLL(s) that do not match the current redist "
            f"({crt}): {', '.join(sorted(stale))}. Rebuild from clean binaries (delete build/).")

    sources: dict[str, Path] = {}
    todo = list(seeds)
    while todo:
        n = todo.pop()
        if n in sources:
            continue
        if n not in crt_files:
            raise VCRuntimeError(f"{n} is imported but not found in {crt}")
        sources[n] = crt_files[n]
        todo += [d.lower() for d in pe_imports(crt_files[n]) if d.lower() in crt_files]
    names = {n: all_names[n] for n in sources}

    def patch(path: Path, imports: set[str]):
        old = [d for d in imports if d.lower() in names]
        if not old:
            return
        replace_needed(str(path), old, {d: names[d.lower()] for d in old}, False, False)

    for n, src in sources.items():
        # Always start from the pristine redist file: the previous copy was patched itself, and
        # patching is deterministic, so the result is the same on every build.
        dst = dest_dir / names[n]
        tmp = dest_dir / (names[n] + ".tmp")
        shutil.copy2(src, tmp)
        patch(tmp, pe_imports(tmp))
        if dst.exists() and dst.read_bytes() == tmp.read_bytes():
            tmp.unlink()
        else:
            if dst.exists():
                dst.unlink()
            os.replace(tmp, dst)
    keep = {v.lower() for v in names.values()}
    for p in dest_dir.glob("*.dll"):
        if MANGLED_RE.match(p.name) and p.name.lower() not in keep:
            p.unlink()
            print(f"[nodebridge] removed stale {p.name}")

    for b in binaries:
        patch(b, bin_imports[b])
    print(f"[nodebridge] bundled VC runtime ({arch}) from {crt}: " + ", ".join(sorted(names.values())))
    return sorted(names.values())


# ---------------------------------------------------------------------------
# File version (VS_FIXEDFILEINFO in the PE resource section)
# ---------------------------------------------------------------------------
def pe_file_version(path: str | Path) -> tuple[int, int, int, int] | None:
    """File version from the PE version resource, e.g. (14, 44, 35211, 0); None if absent."""
    data = Path(path).read_bytes()
    if data[:2] != b"MZ":
        return None
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        return None
    nsec = struct.unpack_from("<H", data, pe + 6)[0]
    opt_size = struct.unpack_from("<H", data, pe + 20)[0]
    opt = pe + 24
    magic = struct.unpack_from("<H", data, opt)[0]
    dd = opt + (112 if magic == 0x20B else 96)
    rsrc_rva, rsrc_size = struct.unpack_from("<II", data, dd + 2 * 8)
    if not rsrc_rva:
        return None
    sec = opt + opt_size
    base = None
    for i in range(nsec):
        vsize, va, rawsize, rawptr = struct.unpack_from("<IIII", data, sec + i * 40 + 8)
        if va <= rsrc_rva < va + max(vsize, rawsize):
            base = rawptr + (rsrc_rva - va)
            break
    if base is None:
        return None

    def entries(o):
        named, ids = struct.unpack_from("<HH", data, o + 12)
        for k in range(named + ids):
            name, off = struct.unpack_from("<II", data, o + 16 + k * 8)
            yield name, off

    # type 16 = RT_VERSION
    for name, off in entries(base):
        if name & 0x80000000 or name != 16:
            continue
        if not off & 0x80000000:
            continue
        for _, off2 in entries(base + (off & 0x7FFFFFFF)):
            if not off2 & 0x80000000:
                continue
            for _, off3 in entries(base + (off2 & 0x7FFFFFFF)):
                if off3 & 0x80000000:
                    continue
                data_rva, size = struct.unpack_from("<II", data, base + off3)
                o = base + (data_rva - rsrc_rva)
                sig = data.find(struct.pack("<I", 0xFEEF04BD), o, o + size)
                if sig < 0:
                    continue
                fv_ms, fv_ls = struct.unpack_from("<II", data, sig + 8)
                return (fv_ms >> 16, fv_ms & 0xFFFF, fv_ls >> 16, fv_ls & 0xFFFF)
    return None
