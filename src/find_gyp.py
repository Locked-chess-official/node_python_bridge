import os
import json
import subprocess
import sys
from pathlib import Path
import struct

python_size = struct.calcsize("P") * 8


def find_node_gyp_cache_path_windows():
    """find node-gyp cache"""
    if 'NODE_GYP_DIR' in os.environ:
        cache_path = Path(os.environ['NODE_GYP_DIR']) / 'Cache'
        if cache_path.exists():
            return cache_path

    if sys.platform == 'win32':
        cache_path = Path(os.environ.get('LOCALAPPDATA', '')) / 'node-gyp' / 'Cache'
        if cache_path.exists():
            return cache_path
    return None


def get_node_config():
    try:
        config_json = subprocess.check_output(
            ["node", "-p", "JSON.stringify(process.config)"],
            stderr=subprocess.DEVNULL
        ).decode()
        return json.loads(config_json)
    except Exception:
        raise RuntimeError("cannot get Node.js config. Make sure Node.js is installed and accessible.")


def get_node_headers():
    """Get Node.js headers and library information."""
    if os.environ.get('NODE_SOURCE_DIR'):
        node_source_dir = Path(os.environ['NODE_SOURCE_DIR'])
        if not node_source_dir.exists():
            raise FileNotFoundError(f"NODE_SOURCE_DIR '{node_source_dir}' does not exist.")
        node_include = node_source_dir / "src"
        v8_include = node_source_dir / "deps" / "v8" / "include"
        uv_include = node_source_dir / "deps" / "uv" / "include"
        release_output = node_source_dir / "out" / "Release"
        debug_output = node_source_dir / "out" / "Debug"
        if not release_output.exists() and not debug_output.exists():
            raise FileNotFoundError("Cannot find Node.js build output. Make sure you have built Node.js.")
        elif release_output.exists():
            node_lib = release_output / ("libnode.lib" if sys.platform == 'win32' else "libnode.a")
        else:
            node_lib = debug_output / ("libnode.lib" if sys.platform == 'win32' else "libnode.a")
        v8_header = v8_include / "v8.h"
        uv_header = uv_include / "uv.h"
        node_header = node_include / "node.h"
        for header in [v8_header, uv_header, node_header]:
            if not header.exists():
                raise FileNotFoundError(f"Missing required header: {header}")
        return {
            'os_name': sys.platform,
            "headers": {
                'include': [
                    str(node_include),
                    str(v8_include),
                    str(uv_include)
                ],
                'node.h': str(node_header),
                'v8.h': str(v8_header),
                'uv.h': str(uv_header),
                'libnode': str(node_lib),
                'static_build': True
            }
        }
    try:
        node_version = subprocess.check_output(['node', '--version']).decode().strip()
    except Exception:
        raise RuntimeError("cannot find Node.js")

    if sys.platform == 'win32':
        cache_path = find_node_gyp_cache_path_windows()
        if cache_path:
            version_dir = cache_path / node_version[1:]
            include_dir = version_dir / "include" / "node"
            lib_candidates = [
                version_dir / "x64" / "node.lib" if python_size == 64 else
                version_dir / "x86" / "node.lib",
            ]
            static_build = True
            for cand in lib_candidates:
                if cand.exists():
                    lib_path = cand
                    static_build = True
                    break
    else:
        config = get_node_config()
        variables = config.get("variables", {})

        static_build = not bool(variables.get("shared_libnode", False))

        include_dir = Path(variables.get("nodedir", "")) / "include" / "node"

        node_lib_file = variables.get("node_lib_file", "libnode.a" if static_build else "libnode.so")
        node_lib_path = variables.get("node_lib_path", "")

        if node_lib_path:
            lib_path = Path(node_lib_path) / node_lib_file
        else:
            node_exec = Path(subprocess.check_output(["node", "-p", "process.execPath"]).decode().strip())
            search_candidates = [
                node_exec.parent / node_lib_file,
                Path("/usr/lib") / node_lib_file,
                Path("/usr/local/lib") / node_lib_file,
            ]
            lib_path = next((p for p in search_candidates if p.exists()), Path(node_lib_file))

    headers = {
        'include': [str(include_dir)],
        'node.h': str(include_dir / 'node.h'),
        'v8.h': str(include_dir / 'v8.h'),
        'uv.h': str(include_dir / 'uv.h'),
        'libnode': str(lib_path),
        'static_build': static_build,
    }

    missing = [k for k, v in headers.items() if isinstance(v, str) and not Path(v).exists()]
    if missing:
        raise FileNotFoundError(f"Missing Node.js headers or libraries: {', '.join(missing)}")

    return {
        'os_name': sys.platform,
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
