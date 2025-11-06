import os
import json
import subprocess
import sys
from pathlib import Path
import struct

python_size = struct.calcsize("P") * 8

def find_node_gyp_cache_path_windows():
    """find node-gyp"""
    if 'NODE_GYP_DIR' in os.environ:
        cache_path = Path(os.environ['NODE_GYP_DIR']) / 'Cache'
        if cache_path.exists():
            return cache_path

    if sys.platform == 'win32':
        cache_path = Path(os.environ.get('LOCALAPPDATA', '')) / 'node-gyp' / 'Cache'
        if cache_path.exists():
            return cache_path
    return None

def get_node_headers():
    """get node.js head files"""
    try:
        node_version = subprocess.check_output(['node', '--version']).decode().strip()
    except:
        raise RuntimeError("cannot find Node.js")
    if sys.platform == 'win32':
        cache_path = find_node_gyp_cache_path_windows()
        if not cache_path:
            raise RuntimeError("cannot find node-gyp cache path")

        version_dir = cache_path / node_version[1:]
        if not version_dir.exists():
            try:
                subprocess.run(['npm', 'install', "node-gyp"], check=True)
                cache_path = find_node_gyp_cache_path_windows()
            except:
                raise RuntimeError(f"cannot download Node.js {node_version} head file")
            else:
                if not cache_path:
                    raise RuntimeError("cannot find node-gyp cache path after install node-gyp")
                
        static_build = True
        lib_dir = version_dir / "x64" / "node.lib" if python_size == 64 else version_dir / "x86" / "node.lib"

        headers = {
            'include': str(version_dir / 'include' / 'node'),
            'node.h': str(version_dir / 'include' / 'node' / 'node.h'),
            'v8.h': str(version_dir / 'include' / 'node' / 'v8.h'),
            'uv.h': str(version_dir / 'include' / 'node' / 'uv.h'),
            'node.lib': str(lib_dir),
            'static_build': static_build
        }

        missing = [k for k, v in headers.items() if isinstance(v, str) and not Path(v).exists()]
        if missing:
            raise RuntimeError(f"cannot find the following files or directories: {', '.join(missing)}")

        return {
            'os_name': 'win32',
            'cache_path': str(cache_path),
            'node_version': node_version,
            'headers': headers
        }

if __name__ == '__main__':
    try:
        result = get_node_headers()
        print(json.dumps(result, indent=2))
    except Exception as e:
        import traceback
        traceback.print_exc()
        sys.exit(1)
