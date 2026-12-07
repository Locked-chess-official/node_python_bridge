"""Shared import helper for the test suite and python_test.py.

Prefer a nodebridge that is already importable (installed wheel / PYTHONPATH /
this interpreter's site-packages). Only if that fails, put the in-repo ``src/``
tree on sys.path (the in-place ``python compile.py`` layout).

Subprocess helpers inherit the parent environment and, when the imported copy
lives outside site-packages, prepend that copy's parent directory to PYTHONPATH
so ``python -m nodebridge`` loads the same package.
"""
from __future__ import annotations

import os
import site
import sys
import sysconfig
from pathlib import Path

REPO_SRC = Path(__file__).resolve().parent.parent / "src"


def ensure_import() -> Path | None:
    """Make ``import nodebridge`` succeed. Returns the path prepended, or None."""
    try:
        import nodebridge  # noqa: F401
        return None
    except ImportError:
        src = str(REPO_SRC)
        if src not in sys.path:
            sys.path.insert(0, src)
        import nodebridge  # noqa: F401
        return REPO_SRC


def package_root() -> Path:
    """Directory that must be on sys.path for ``import nodebridge``."""
    import nodebridge
    return Path(nodebridge.__file__).resolve().parent.parent


def _site_dirs() -> list[Path]:
    dirs: list[Path] = []
    for p in (
        *list(getattr(site, "getsitepackages", lambda: [])() or []),
        getattr(site, "getusersitepackages", lambda: None)(),
        sysconfig.get_path("purelib"),
        sysconfig.get_path("platlib"),
    ):
        if not p:
            continue
        try:
            dirs.append(Path(p).resolve())
        except OSError:
            pass
    return dirs


def installed_in_site_packages() -> bool:
    """True if the imported nodebridge lives in this interpreter's site-packages."""
    root = package_root()
    return any(root == d or d in root.parents for d in _site_dirs())


def subprocess_env(extra: dict | None = None) -> dict:
    """Environment for a child that should import the same nodebridge as this process."""
    e = dict(os.environ)
    if not installed_in_site_packages():
        root = str(package_root())
        e["PYTHONPATH"] = root + os.pathsep + e.get("PYTHONPATH", "")
    if extra:
        e.update(extra)
    return e
