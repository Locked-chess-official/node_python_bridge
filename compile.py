from pathlib import Path
from src.get_python_config import get_python_include_dir, get_python_lib_file, get_python_lib_dir
from src.find_gyp import get_node_headers
import os
import subprocess
import sys
from importlib import machinery
import shlex
import re
import shutil

VSLOCATE = r"C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat"
NODE_CONFIG = get_node_headers()
PYTHON_INCLUDE_DIR = get_python_include_dir()
PYTHON_LIB_DIR = get_python_lib_dir()
PYTHON_LIB_FILE = get_python_lib_file()
PYTHON_ABI = machinery.EXTENSION_SUFFIXES[0]

def run_vcvars():
    """运行 vcvars64.bat 并获取环境变量"""
    cmd = f'"{VSLOCATE}" && set'
    env_output = subprocess.check_output(cmd, shell=True, text=True)
    new_env = dict(os.environ)
    for line in env_output.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        new_env[key.upper()] = val
    print("[+] VS 编译环境加载成功")
    return new_env

def build_windows():
    """使用 MSVC 编译 pyd"""
    if sys.argv[1:] and sys.argv[1] == "--debug-python":
        PYTHON_DEBUG = "/DPYTHON_DEDUG_STDOUT"
    else:
        PYTHON_DEBUG = ""
    env = run_vcvars()
    node_include = NODE_CONFIG['headers']['include']
    if isinstance(node_include, list):
        node_include = "\" /I \"".join(node_include)
    node_lib = NODE_CONFIG["headers"]['libnode']
    if node_lib.endswith("libnode.lib"):
        v8_libdir = Path(os.path.dirname(node_lib)) / "lib"
        v8_platform_lib = v8_libdir / "v8_libplatform.lib"
    elif node_lib.endswith("libnode.a"):
        raise RuntimeError("静态编译目前仅支持 Windows 平台的 MSVC 编译")
    else:
        raise RuntimeError(f"无法识别的 Node.js 库文件: {node_lib}")
    command = f"""\
cl /std:c++20 /Zc:__cplusplus /LD /MD /EHsc {PYTHON_DEBUG} /I "{node_include}" /I "{PYTHON_INCLUDE_DIR}" \
    /I ""include /Fe:"src\\nodebridge\\nodebridge{PYTHON_ABI}" src/nodebridge.cc src/nodewrapper.cc \
    "{node_lib}" "{PYTHON_LIB_DIR + '\\' + PYTHON_LIB_FILE}" "{v8_platform_lib}" /link /DLL 
    """
    subprocess.run(shlex.split(command), env=env)
    
if __name__ == "__main__":
    if sys.platform == "win32":
        build_windows()
    else:
        print("目前仅支持 Windows 平台的编译。")