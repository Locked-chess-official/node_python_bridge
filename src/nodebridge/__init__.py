import os
import ctypes

if os.environ.get("NODE_SOURCE_DIR"):
    import sys
    from pathlib import Path
    node_source_dir = Path(os.environ['NODE_SOURCE_DIR'])
    _release_dir = node_source_dir / "out" / "Release"
    _debug_dir = node_source_dir / "out" / "Debug"
    if _release_dir.exists():
        _path = _release_dir
    elif _debug_dir.exists():
        _path = _debug_dir
    else:
        raise FileNotFoundError("Could not find node DLL")
    if sys.platform == 'win32':
        DLL_PATH = str(_path / "libnode.dll")
    else:
        DLL_PATH = str(_path / "libnode.so")
elif os.environ.get("NODE_DLL_PATH"):
    DLL_PATH = os.environ["NODE_DLL_PATH"]
else:
    dirname = os.path.dirname(__file__)
    DLL_PATH = f"{dirname}/lib/node.dll" if os.name == 'nt' else f"{dirname}/lib/libnode.so"

ctypes.cdll.LoadLibrary(DLL_PATH)
from .nodebridge import *