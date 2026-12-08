"""Fetch a prebuilt shared Node.js (libnode.dll) for Windows.

Prebuilt trees are published by https://github.com/Locked-chess-official/windows_node_build
as one GitHub Release per Node.js version. Assets:

    libnode-win-<arch>.zip            trimmed NODE_SOURCE_DIR tree
    libnode-win-<arch>.zip.sha256     "<hash>  <name>" sidecar (uploaded last = finished)
    libnode-win-<arch>-pdb.zip        debug symbols (optional; off by default)

<arch> is x64, arm64, or x86 (x86 is only published for Node.js <= 22).

Environment / CLI:

    NODEBRIDGE_LIBNODE_URL      URL (https://, file://) or local path of a .zip / .tar.gz
    NODEBRIDGE_LIBNODE_REPO     "owner/name" (default: Locked-chess-official/windows_node_build)
    NODEBRIDGE_LIBNODE_TAG      release tag: v26.14.0 or 26.14.0 (default: the pinned
                                DEFAULT_TAG, or DEFAULT_X86_TAG for x86). Use "latest" to pick
                                the newest finished release that has the requested asset.
    NODEBRIDGE_LIBNODE_ARCH     x64 | x86 | arm64 (default: this Python / cross-compile target)
    NODEBRIDGE_LIBNODE_ASSET    asset name (default: libnode-win-<arch>.zip)
    NODEBRIDGE_LIBNODE_SHA256   optional; overrides the published sidecar
    NODEBRIDGE_LIBNODE_PDB      1 = also download the -pdb.zip (default: off)
    NODEBRIDGE_FETCH_LIBNODE    0 = never auto-fetch; 1 = fetch even if a local tree exists
    GITHUB_TOKEN / GH_TOKEN     optional, for API (and downloads) if rate-limited

The archive is a trimmed Node.js tree (no top-level folder):

    src/*.h  deps/v8/include/  deps/uv/include/  config.gypi  BUILD-INFO.json
    out/Release/libnode.dll  out/Release/libnode.lib  (optionally deps/npm/)

On Windows, setup.py / find_node.py call this automatically when NODE_SOURCE_DIR /
NODE_LIBRARY are unset and no local source tree is found (or when TAG/URL/REPO is
set). Cache: build/libnode-prebuilt/<tag>-<arch>/.

    python tools/fetch_libnode.py [--dest DIR] [--tag v26.14.0] [--arch x64]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import sysconfig
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ARCHES = ("x64", "x86", "arm64")
DEFAULT_REPO = "Locked-chess-official/windows_node_build"
# Pinned known-good release (x64 + arm64 published and checksum-verified).
# Override with NODEBRIDGE_LIBNODE_TAG or --tag; "latest" uses the GitHub API.
# x86 has its own pin (DEFAULT_X86_TAG) because v26 has no x86 assets.
DEFAULT_TAG = "v26.14.0"
# x86 (32-bit) libnode is only published for Node.js <= 22: newest v22.x release that has it.
# Used when no tag is given explicitly (NODEBRIDGE_LIBNODE_TAG / --tag) and the arch is x86.
DEFAULT_X86_TAG = "v22.23.5"
DEFAULT_ASSET = "libnode-win-{arch}.zip"
MARKER = ".nodebridge-source"
_X86_MAX_MAJOR = 22
_RETRIES = 3
_UA = "nodebridge-fetch-libnode"


def normalize_tag(tag: str) -> str:
    """Accept 'v26.14.0' or '26.14.0'. Leave 'latest' and other refs alone."""
    tag = (tag or "").strip()
    if re.fullmatch(r"\d+\.\d+\.\d+", tag):
        return "v" + tag
    return tag


def tag_major(tag: str) -> int | None:
    m = re.fullmatch(r"v?(\d+)\.\d+\.\d+", (tag or "").strip())
    return int(m.group(1)) if m else None


def parse_sha256_sidecar(text: str) -> str | None:
    """Parse a coreutils / GitHub 'hash  name' sidecar (CRLF ok)."""
    m = re.match(r"\s*([0-9a-fA-F]{64})(?:\s+|$)", text)
    return m.group(1) if m else None


def target_arch() -> str:
    """Windows arch for the libnode to fetch (x64 / x86 / arm64).

    Priority: NODEBRIDGE_LIBNODE_ARCH, then cross-compile hints
    (VSCMD_ARG_TGT_ARCH, _PYTHON_HOST_PLATFORM, SETUPTOOLS plat-name /
    sysconfig.get_platform()), then this Python's platform.
    """
    env = (os.environ.get("NODEBRIDGE_LIBNODE_ARCH") or "").strip().lower()
    if env:
        return _canonical_arch(env, source="NODEBRIDGE_LIBNODE_ARCH")

    vs = (os.environ.get("VSCMD_ARG_TGT_ARCH") or "").strip().lower()
    if vs:
        return _canonical_arch(vs, source="VSCMD_ARG_TGT_ARCH")

    host = (os.environ.get("_PYTHON_HOST_PLATFORM") or "").strip().lower()
    if host:
        return _arch_from_plat(host)

    plat = sysconfig.get_platform().lower()  # win-amd64 / win32 / win-arm64
    return _arch_from_plat(plat)


def _canonical_arch(value: str, source: str = "arch") -> str:
    aliases = {
        "amd64": "x64", "x86_64": "x64", "x64": "x64",
        "win32": "x86", "ia32": "x86", "x86": "x86",
        "aarch64": "arm64", "arm64": "arm64",
    }
    arch = aliases.get(value, value)
    if arch not in ARCHES:
        raise SystemExit(f"{source}={value!r}: expected one of {', '.join(ARCHES)}")
    return arch


def _arch_from_plat(plat: str) -> str:
    plat = plat.lower().replace("_", "-")
    if "arm64" in plat or plat.endswith("aarch64"):
        return "arm64"
    if plat in ("win32", "win-x86", "win-32") or plat.endswith("-x86") or plat.endswith("-win32"):
        return "x86"
    return "x64"


def default_tag(arch: str | None = None) -> str:
    """Pinned release tag for `arch` when no tag is requested: v22.23.5 for x86, v26.14.0 otherwise."""
    return DEFAULT_X86_TAG if (arch or target_arch()) == "x86" else DEFAULT_TAG


def default_asset(arch: str | None = None) -> str:
    return DEFAULT_ASSET.format(arch=arch or target_arch())


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _falsey(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("0", "false", "no", "off")


def fetch_disabled() -> bool:
    return _falsey("NODEBRIDGE_FETCH_LIBNODE")


def explicitly_requested() -> bool:
    """User asked to fetch (tag/url/repo/switch), even if a local tree exists."""
    if fetch_disabled():
        return False
    if _truthy("NODEBRIDGE_FETCH_LIBNODE"):
        return True
    return bool(
        os.environ.get("NODEBRIDGE_LIBNODE_URL")
        or os.environ.get("NODEBRIDGE_LIBNODE_REPO")
        or os.environ.get("NODEBRIDGE_LIBNODE_TAG")
        or os.environ.get("NODEBRIDGE_LIBNODE_ASSET")
        or os.environ.get("NODEBRIDGE_LIBNODE_SHA256")
    )


def requested() -> bool:
    """Backward-compatible: an explicit fetch was requested."""
    return explicitly_requested()


def _request_headers(url: str) -> dict[str, str]:
    headers = {"User-Agent": _UA}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and (
        url.startswith("https://api.github.com/")
        or url.startswith("https://github.com/")
    ):
        headers["Authorization"] = f"Bearer {token}"
        if url.startswith("https://api.github.com/"):
            headers["Accept"] = "application/vnd.github+json"
    return headers


def _http_get(url: str, timeout: int = 60, retries: int = _RETRIES) -> bytes:
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=_request_headers(url))
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (404, 401, 403, 410):
                raise
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        if attempt < retries:
            time.sleep(2 * attempt)
    assert last is not None
    raise last


def latest_tag_with_asset(repo: str, asset: str) -> str:
    """Newest vX.Y.Z release of `repo` that has a finished `asset` (.sha256 present)."""
    try:
        data = json.loads(_http_get(f"https://api.github.com/repos/{repo}/releases?per_page=100"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SystemExit(
            f"cannot list releases of {repo} ({e}); set NODEBRIDGE_LIBNODE_TAG "
            f"(e.g. {DEFAULT_TAG}) or GITHUB_TOKEN"
        ) from None
    best = None
    for rel in data:
        tag = rel.get("tag_name", "")
        m = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", tag)
        if not m or rel.get("draft") or rel.get("prerelease"):
            continue
        names = {a.get("name") for a in rel.get("assets", [])}
        if asset in names and f"{asset}.sha256" in names:
            key = tuple(int(x) for x in m.groups())
            if best is None or key > best[0]:
                best = (key, tag)
    if best is None:
        raise SystemExit(f"no release of {repo} has a finished {asset}")
    return best[1]


def _release_asset_names(repo: str, tag: str) -> list[str]:
    try:
        data = json.loads(_http_get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise
    return sorted(a.get("name") or "" for a in data.get("assets") or [] if a.get("name"))


def _tags_with_finished_asset(repo: str, asset: str, limit: int = 8) -> list[str]:
    try:
        data = json.loads(_http_get(f"https://api.github.com/repos/{repo}/releases?per_page=100"))
    except (urllib.error.URLError, OSError, ValueError):
        return []
    tags = []
    for rel in data:
        tag = rel.get("tag_name", "")
        if not re.fullmatch(r"v\d+\.\d+\.\d+", tag) or rel.get("draft") or rel.get("prerelease"):
            continue
        names = {a.get("name") for a in rel.get("assets", [])}
        if asset in names and f"{asset}.sha256" in names:
            tags.append(tag)
        if len(tags) >= limit:
            break
    return tags


def _missing_asset_message(url: str, repo: str, tag: str, asset: str, arch: str) -> str:
    lines = [f"no such asset: {url}"]
    major = tag_major(tag)
    if arch == "x86" and major is not None and major > _X86_MAX_MAJOR:
        lines.append(f"x86 (32-bit) libnode is only published for Node.js <= {_X86_MAX_MAJOR}; {tag} has none.")
    try:
        names = [n for n in _release_asset_names(repo, tag) if n.startswith("libnode-win-") and n.endswith(".zip") and not n.endswith("-pdb.zip")]
        if names:
            lines.append(f"available finished-style zips in {repo}@{tag}: {', '.join(names)}")
        else:
            lines.append(f"release {tag} of {repo} was not found, or has no libnode-win-*.zip assets yet.")
        others = _tags_with_finished_asset(repo, asset)
        if others:
            lines.append(f"tags that have a finished {asset}: {', '.join(others)}")
    except (urllib.error.URLError, OSError, ValueError):
        pass
    lines.append(f"hint: set NODEBRIDGE_LIBNODE_TAG (e.g. {DEFAULT_TAG}) and NODEBRIDGE_LIBNODE_ARCH to one of {', '.join(ARCHES)}")
    return "\n".join(lines)


def resolve_url(url: str | None = None, repo: str | None = None, tag: str | None = None,
                asset: str | None = None) -> str:
    url = url or os.environ.get("NODEBRIDGE_LIBNODE_URL")
    if url:
        return url
    repo = (repo or os.environ.get("NODEBRIDGE_LIBNODE_REPO") or DEFAULT_REPO).strip()
    arch = target_arch()
    tag = normalize_tag(tag or os.environ.get("NODEBRIDGE_LIBNODE_TAG") or default_tag(arch))
    asset = asset or os.environ.get("NODEBRIDGE_LIBNODE_ASSET") or default_asset(arch)
    if tag == "latest":
        tag = latest_tag_with_asset(repo, asset)
    major = tag_major(tag)
    if arch == "x86" and major is not None and major > _X86_MAX_MAJOR:
        raise SystemExit(
            f"x86 (32-bit) libnode is only published for Node.js <= {_X86_MAX_MAJOR}, "
            f"not {tag}. Use NODEBRIDGE_LIBNODE_ARCH=x64 or a Node.js <= {_X86_MAX_MAJOR} tag "
            f"(e.g. v22.23.5)."
        )
    return f"https://github.com/{repo}/releases/download/{tag}/{asset}"


def _published_sha256(url: str) -> str | None:
    if not re.match(r"https://github\.com/[^/]+/[^/]+/releases/download/", url):
        return None
    try:
        text = _http_get(url + ".sha256").decode("ascii", "replace")
    except (urllib.error.URLError, OSError):
        return None
    return parse_sha256_sidecar(text)


def _valid(root: Path) -> bool:
    return ((root / "src" / "node.h").exists()
            and (root / "out" / "Release" / "libnode.dll").exists()
            and (root / "out" / "Release" / "libnode.lib").exists())


def _download(url: str, target: Path, timeout: int = 180):
    if "://" not in url:
        shutil.copyfile(url, target)
        return
    last: Exception | None = None
    for attempt in range(1, _RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers=_request_headers(url))
            with urllib.request.urlopen(req, timeout=timeout) as r, open(target, "wb") as f:
                shutil.copyfileobj(r, f)
            return
        except urllib.error.HTTPError as e:
            if e.code in (404, 401, 403, 410):
                raise
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        if target.exists():
            target.unlink()
        if attempt < _RETRIES:
            time.sleep(2 * attempt)
    assert last is not None
    raise last


def _extract(archive: Path, out: Path):
    out.mkdir(parents=True, exist_ok=True)
    root = out.resolve()
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            for n in z.namelist():
                if not (root / n).resolve().is_relative_to(root):
                    raise SystemExit(f"unsafe path in archive: {n}")
            z.extractall(out)
    else:
        with tarfile.open(archive) as t:
            for m in t.getmembers():
                if not (root / m.name).resolve().is_relative_to(root):
                    raise SystemExit(f"unsafe path in archive: {m.name}")
            t.extractall(out)


def _cache_slot(dest: Path, url: str) -> Path:
    m = re.match(
        r"https://github\.com/[^/]+/[^/]+/releases/download/([^/]+)/(libnode-win-[^/]+)\.zip$",
        url,
    )
    if m:
        arch_m = re.search(r"libnode-win-([a-z0-9]+)", m.group(2))
        suffix = f"{m.group(1)}-{arch_m.group(1)}" if arch_m else m.group(1)
        return dest / suffix
    return dest


def _verify(archive: Path, sha256: str, url: str):
    got = hashlib.sha256(archive.read_bytes()).hexdigest()
    if got.lower() != sha256.lower():
        raise SystemExit(f"sha256 mismatch for {url}: expected {sha256}, got {got}")


def fetch(dest: Path, url: str | None = None, sha256: str | None = None,
          with_pdb: bool | None = None) -> Path:
    """Download + extract into `dest` (cached per tag/arch); returns the tree root."""
    try:
        url = resolve_url(url)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"cannot resolve prebuilt libnode URL ({e})") from None
    explicit_sha = sha256 or os.environ.get("NODEBRIDGE_LIBNODE_SHA256") or None
    dest = Path(dest)
    slot = _cache_slot(dest, url)
    root = slot / "root"
    marker = slot / MARKER
    wanted = f"{url}\n{(explicit_sha or '').lower()}"
    if _valid(root) and marker.exists() and marker.read_text(encoding="utf-8").strip() == wanted.strip():
        if with_pdb or (with_pdb is None and _truthy("NODEBRIDGE_LIBNODE_PDB")):
            _maybe_fetch_pdb(url, root, only_if_missing=True)
        return root
    if slot.exists():
        shutil.rmtree(slot)
    slot.mkdir(parents=True)
    archive = slot / "archive.bin"
    print(f"[nodebridge] fetching prebuilt libnode: {url}", file=sys.stderr)
    try:
        _download(url, archive)
    except urllib.error.HTTPError as e:
        repo = (os.environ.get("NODEBRIDGE_LIBNODE_REPO") or DEFAULT_REPO).strip()
        tag = normalize_tag(os.environ.get("NODEBRIDGE_LIBNODE_TAG") or DEFAULT_TAG)
        asset = os.environ.get("NODEBRIDGE_LIBNODE_ASSET") or default_asset()
        # Recover tag/asset from the URL when possible.
        m = re.search(r"/releases/download/([^/]+)/([^/]+)$", url)
        if m:
            tag, asset = m.group(1), m.group(2)
        if e.code == 404:
            raise SystemExit(_missing_asset_message(url, repo, tag, asset, target_arch())) from None
        raise SystemExit(f"download failed ({e.code}): {url}") from None
    sha256 = explicit_sha or _published_sha256(url)
    if sha256:
        _verify(archive, sha256, url)
    else:
        print(f"[nodebridge] warning: no sha256 sidecar or NODEBRIDGE_LIBNODE_SHA256 for {url}",
              file=sys.stderr)
    extract_root = slot / "root"
    _extract(archive, extract_root)
    archive.unlink()
    root = extract_root
    if not _valid(root):
        subs = [p for p in root.iterdir() if p.is_dir()]
        if len(subs) == 1 and _valid(subs[0]):
            flat = slot / "root_flat"
            shutil.move(str(subs[0]), str(flat))
            shutil.rmtree(root)
            flat.rename(extract_root)
            root = extract_root
    if not _valid(root):
        raise SystemExit(
            f"{url}: archive does not look like a trimmed Node.js tree "
            "(need src/node.h and out/Release/libnode.dll + libnode.lib)"
        )
    info = root / "BUILD-INFO.json"
    if info.exists() and "NODEBRIDGE_LIBNODE_ASSET" not in os.environ:
        try:
            built = json.loads(info.read_text(encoding="utf-8")).get("arch")
        except ValueError:
            built = None
        if built and built != target_arch():
            print(f"[nodebridge] warning: {url} is a {built} build, but this Python is "
                  f"{target_arch()} (set NODEBRIDGE_LIBNODE_ARCH)", file=sys.stderr)
    if with_pdb or (with_pdb is None and _truthy("NODEBRIDGE_LIBNODE_PDB")):
        _maybe_fetch_pdb(url, root, only_if_missing=False)
    marker.write_text(wanted if explicit_sha else f"{url}\n", encoding="utf-8")
    return root


def _maybe_fetch_pdb(zip_url: str, root: Path, only_if_missing: bool) -> None:
    pdb = root / "out" / "Release" / "libnode.pdb"
    if only_if_missing and pdb.exists():
        return
    if not re.match(r"https://github\.com/[^/]+/[^/]+/releases/download/.*libnode-win-[^/]+\.zip$", zip_url):
        print("[nodebridge] warning: cannot derive pdb URL from", zip_url, file=sys.stderr)
        return
    # libnode-win-x64.zip -> libnode-win-x64-pdb.zip
    pdb_url = re.sub(r"\.zip$", "-pdb.zip", zip_url)
    tmp = root.parent / "pdb.bin"
    print(f"[nodebridge] fetching pdb: {pdb_url}", file=sys.stderr)
    try:
        _download(pdb_url, tmp)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"pdb download failed ({e.code}): {pdb_url}") from None
    sidecar = _published_sha256(pdb_url)
    if sidecar:
        _verify(tmp, sidecar, pdb_url)
    _extract(tmp, root)
    tmp.unlink(missing_ok=True)


def download_and_verify(url: str, dest: Path, sha256: str | None = None) -> Path:
    """Download an archive to `dest` and verify sha256; do not extract. Returns dest."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"[nodebridge] downloading {url} -> {dest}", file=sys.stderr)
    try:
        _download(url, dest)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"download failed ({e.code}): {url}") from None
    sha256 = sha256 or os.environ.get("NODEBRIDGE_LIBNODE_SHA256") or _published_sha256(url)
    if not sha256:
        raise SystemExit(f"no sha256 available for {url}")
    _verify(dest, sha256, url)
    return dest


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dest", default=str(Path(__file__).resolve().parent.parent / "build" / "libnode-prebuilt"))
    ap.add_argument("--url")
    ap.add_argument("--repo")
    ap.add_argument("--tag")
    ap.add_argument("--asset")
    ap.add_argument("--arch", choices=ARCHES, help="default: architecture of this Python / VS target")
    ap.add_argument("--sha256")
    ap.add_argument("--pdb", action="store_true", help="also download libnode-win-<arch>-pdb.zip")
    ap.add_argument("--download-only", action="store_true",
                    help="download and verify the zip, do not extract")
    a = ap.parse_args()
    if a.arch:
        os.environ["NODEBRIDGE_LIBNODE_ARCH"] = a.arch
    if a.repo:
        os.environ["NODEBRIDGE_LIBNODE_REPO"] = a.repo
    if a.tag:
        os.environ["NODEBRIDGE_LIBNODE_TAG"] = a.tag
    if a.asset:
        os.environ["NODEBRIDGE_LIBNODE_ASSET"] = a.asset
    url = resolve_url(a.url, a.repo, a.tag, a.asset)
    if a.download_only:
        dest = Path(a.dest)
        if dest.exists() and dest.is_dir():
            dest = dest / Path(url).name
        print(download_and_verify(url, dest, a.sha256))
        return
    print(fetch(Path(a.dest), url, a.sha256, with_pdb=True if a.pdb else None))


if __name__ == "__main__":
    main()
