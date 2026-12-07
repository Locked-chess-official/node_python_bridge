# node_python_bridge

C++ 实现的 Node.js ⇄ Python 双向桥接。

* `src/pybridge.cc` / `src/pywrapper.cc`（node-gyp, `binding.gyp`）：Node 调用 Python。
* `src/nodebridge.cc` / `src/nodewrapper.cc`（setup.py）：**Python 调用 Node**（本文档）。

## Python 调用 Node

```python
from nodebridge import NodeInterpreter

a = NodeInterpreter()                 # 每个对象 = 独立的 isolate + context + 事件循环
b = NodeInterpreter()

a.run("var x = 1; let y = 2; function f(v) { return v * 2 }")
a.run("x = f(x) + y")                 # 同一解释器的所有 run() 共享同一个全局命名空间
print(a["x"], b.run("typeof x"))      # 4 'undefined'  —— 不同解释器互相隔离

# ESM：静态 import / export / 顶层 await / import() / import.meta
a.run("import fs from 'node:fs'; import { join } from 'node:path'")
a.run("const m = await import('./lib/math.mjs'); m.add(1, 2)")
a.run("import pkg from 'some-npm-package'")        # 从 cwd 的 node_modules 解析
print(a.run("join('a', 'b')"))                      # import 进来的绑定后续 run() 仍可用

f = a.run("(p, q) => p + q"); f(1, 2)               # JS 函数 -> NodeObject，可直接调用
a.require("path").basename("/x/y.txt")              # CommonJS require
ns = a.import_module("./lib/math.mjs")              # 动态 import，返回模块命名空间
a.run("fetchSomething()", await_result=True)        # 等待 Promise 结果
a.spin_event_loop()                                 # 跑完挂起的定时器 / I/O
a.close()                                           # 或 with NodeInterpreter() as a: ...
```

`NodeInterpreter(cwd=None, argv=None, exec_argv=None)`：`cwd` 决定相对路径 / 裸模块名的解析目录（默认 `os.getcwd()`）。

返回值：`undefined/null → None`，boolean/number/string/BigInt → Python 对应类型（整数值的 number 返回 `int`），
其它（对象、数组、函数、Promise……）→ `NodeObject`（支持 `obj.prop`、`obj["k"]`、`obj(...)`、`.to_python()`、`.wait()`）。
注意 `NodeObject` 自身的方法名（`get/set/call/wait/keys/release/to_python`）会遮蔽同名 JS 属性，此时用 `obj["get"](...)`。
JS 异常 → `nodebridge.JSError`（属性 `js_name/js_message/js_stack/js_value`）；未捕获异常、未处理的 Promise
rejection 也会抛到 Python，而不会结束进程；`process.exit()` 只停止该解释器。

### `python -m nodebridge`：当作 `node` 命令行用

```sh
python -m nodebridge script.js arg1 arg2       # 运行脚本（CommonJS / ESM 自动判断，require.main === module 成立）
python -m nodebridge -e "console.log(1+1)"     # 执行代码
python -m nodebridge -p "process.version"      # 执行并打印结果
echo "console.log(42)" | python -m nodebridge -  # 从 stdin 读脚本
python -m nodebridge -v                        # Node 版本
python -m nodebridge npm install left-pad      # 运行 npm（也支持 npx）
```

行为尽量与 node 一致：`process.argv = [python, <脚本绝对路径>, ...参数]`；退出码为 `process.exit(n)` / `process.exitCode`，未捕获异常为 1
（堆栈打印到 stderr）；事件循环会跑到结束并触发 `beforeExit`。不支持 node 的 `--选项`（遇到会报错退出，状态码 9）。

`npm` / `npx` 会在嵌入的 Node 里运行 npm CLI，按以下顺序查找 `npm-cli.js`：`NODEBRIDGE_NPM_CLI`（文件或 npm 包目录）→ 构建时记录的
`<node源码>/deps/npm` → `NODE_SOURCE_DIR/deps/npm` → PATH 上 `node` / `npm` 旁边的安装目录。找不到时退出码 127 并提示。
注意：npm 的生命周期脚本里 `process.execPath` 是 python；为此运行 npm 时若未设置 `NODE`，会把它设为 PATH 上的 `node`。
用源码编译的 Node 版本号带 `-pre` 后缀时，npm 会打印一条“does not support Node.js”的警告，无害。

### 设计

* 进程内只初始化一次 Node（`node::InitializeOncePerProcess`），共享一个 `MultiIsolatePlatform`。
* 每个 `NodeInterpreter` 拥有一个 `node::CommonEnvironmentSetup`（独立的 V8 isolate、context、libuv loop、
  `node::Environment`），用 `v8::Locker` 进入，所以多个解释器可在同一线程交替使用且完全隔离。
* 代码通过内嵌的 `src/js/bootstrap.js` 执行：普通脚本直接 `vm.runInThisContext`（顶层 `var/let/const/function`
  天然落在同一个全局作用域）；含 `import`/`export`/顶层 `await`/`import.meta` 的代码先用 acorn
  （`third_party/acorn`，Node 自带的同版本）改写：`import x from 'm'` → `x = (await import('m')).default` 等，
  顶层声明提升为全局 `var`，再包进 async 函数执行。`import()` 走 Node 真正的 ESM loader
  （`vm.constants.USE_MAIN_CONTEXT_DEFAULT_LOADER`），因此 `node:` 内置模块、本地文件、npm 包、JSON（`with {type:'json'}`）、CJS 都可用。
* 之前无法 import 的原因：旧实现只创建了裸 V8 isolate/context，没有 Node Environment，也没有 ESM loader。

* 扩展模块使用 Limited API：`NodeInterpreter` / `NodeObject` 是用 `PyType_FromModuleAndSpec` 创建的堆类型
  （没有静态 `PyTypeObject`），类型、`JSError`、默认解释器都放在**模块状态**里（多阶段初始化 `PyModuleDef_Init` + `Py_mod_exec`，
  经 `PyType_GetModuleState` 取用），没有进程级全局 `PyObject*`。`NodeObject` 持有解释器的强引用，因此支持循环 GC（traverse/clear）；
  两个类型都是 immutable 且不可继承，`NodeObject` 禁止直接实例化。Node.js 是进程级单例，所以模块只能在主解释器加载（子解释器会得到 ImportError）。
* 实例布局按稳定 ABI 版本选择（`src/nodebridge.cc` 顶部有详细注释；模块属性 `nodebridge.nodebridge._LAYOUT` / `_LIMITED_API` 可查询实际用的是哪种）：
  * `Py_LIMITED_API < 3.12`（**cp310-abi3**，3.10/3.11 用）：`struct { PyObject_HEAD; 数据 }`，数据在编译期常量偏移处，
    `basicsize = sizeof(结构体)`。该宏在 3.10/3.11 的头文件里可用，也不在文档列出的 Limited API 集合内，但 GIL 版 3.10–3.15 上对象头布局一致。
  * `Py_LIMITED_API >= 3.12`（**cp312-abi3** 与 **abi3t**）：PEP 697——`basicsize` 取负数，数据用 `PyObject_GetTypeData()` 访问；
    不嵌入也不解引用 `PyObject`。`GetTypeData` 本身是一次约 2 ns 的函数调用，所以**首次分配时测出偏移并缓存**（类型不可继承，同一类型所有实例偏移相同，
    两个类型都继承 `object`，偏移相同，分配时会校验）；之后访问和 `PyObject_HEAD` 一样快。
  * 旧的“运行时读 `object.__basicsize__` 算偏移”路径已删除。
  * 微基准（`tools/bench/`，3.12/3.14，ns/次访问）：`PyObject_HEAD` 0.28、运行时偏移 0.28、`GetTypeData` 1.8–2.2、缓存偏移 0.27。
    端到端（`o['a']`、`f(1)`、`repr`）四种实现的差异在测量噪声（±5%）内：JS 调用本身约 1 µs，布局选择对速度没有可测影响，
    选 cp312 的理由是“只用文档列出的 Limited API 且不依赖对象头布局”，不是速度。
* 线程安全：Node/V8/libuv 本质上是单线程的，所以所有入口（方法、getset、`tp_new`/`repr`/`call`/下标等槽）都包在
  一个进程级递归锁里（`NB_LOCKED`，递归是因为 JS→Python 回调可能再进入 nodebridge）；锁被占用时先
  `PyEval_SaveThread()` 脱离线程状态再等待，避免持 GIL 阻塞（GIL 版）或阻塞 stop-the-world（free-threaded 版）。
  多个 Python 线程可以同时使用（同一个或不同的）`NodeInterpreter`，调用会被串行化，不会并行执行 JS。
  `tp_dealloc`/`tp_clear` 运行在 GC 里，**不能**在那里释放 GIL 等锁（会让别的线程在一次回收中途运行，实测会崩），
  所以它们只 `try_lock`：拿不到时把 V8 句柄（或整个 NodeInstance）放进待释放队列，由下一个拿到锁的线程释放；
  `tp_traverse` 不加锁。活对象集合和该队列由一个只做指针操作的小 `std::mutex` 保护。
限制：被改写的代码里，import 绑定是普通全局变量（不是 live binding）；若之前用 `let/const` 声明了同名变量，
再用 import 引入同名绑定会报重复声明。

## 构建

两边都只使用 **Python Limited API**。`nodebridge` 同一平台最多三种 wheel（`NODEBRIDGE_ABI` 选择，见下表）：

| wheel | `Py_LIMITED_API` | 实例布局 | 适用 |
| --- | --- | --- | --- |
| `cp310-abi3` | `0x030A0000` | `PyObject_HEAD` | 所有 GIL 版 CPython ≥ 3.10（3.10/3.11 只能用它） |
| `cp312-abi3` | `0x030C0000` | PEP 697（`PyObject_GetTypeData`） | 所有 GIL 版 CPython ≥ 3.12 |
| `cp315-abi3.abi3t` | `0x030F0000` + `Py_TARGET_ABI3T` | PEP 697 + PEP 793 模块 | free-threaded 3.15t+ **和** GIL 版 3.15+（pip 在 3.15 上会优先于 cp312-abi3 选它） |

模块文件名：Windows 一律 `nodebridge.pyd`；Linux/macOS 的 abi3 是 `nodebridge.abi3.so`，abi3t 是 `nodebridge.abi3t.so`。
**同时存在时 pip 优先选更高的 abi3 标签**：3.10/3.11 装 `cp310-abi3`，3.12/3.13/3.14 装 `cp312-abi3`，
GIL 版 3.15 和 3.15t 都装 `cp315-abi3.abi3t`（PEP 803 双标签里的 `cp315-abi3` 比 `cp312-abi3` 优先级高）。
已用 `pip install --no-index --find-links <同时放了三个 wheel 的目录>` 验证，`smoke.py` 会打印并校验实际装到的变体，见 CI 的 `resolve-*` 任务。

`NODEBRIDGE_ABI`：

| 值 | 结果 |
| --- | --- |
| `auto`（默认） | GIL 版：构建 Python < 3.12 → `abi3-310`，≥ 3.12 → `abi3-312`；free-threaded ≥ 3.15 → `abi3t`；3.13t/3.14t → `none`（没有 Limited API） |
| `abi3` | 同 GIL 版的 `auto` |
| `abi3-310` | 强制 cp310-abi3，任何 ≥ 3.10 的 GIL 版 Python 都能构建（也可用 3.12+ 构建 cp310 版） |
| `abi3-312` | 强制 cp312-abi3，构建 Python 必须 ≥ 3.12（否则报错） |
| `abi3t` | 见下节 |
| `none` | 按版本构建（`cp3XY-cp3XY`） |

### abi3t（PEP 803，free-threaded 3.15t+）

CPython 3.15 新增了 free-threaded 也能用的稳定 ABI **abi3t**。由 `NODEBRIDGE_ABI` 选择：

* `NODEBRIDGE_ABI=abi3t`：`Py_LIMITED_API=Py_TARGET_ABI3T=0x030F0000`，**同时**满足 abi3 与 abi3t（文档推荐的做法），模块 `nodebridge.abi3t.so` / `.pyd`，
  可在 3.15t+ **和** GIL 版 3.15+ 上加载（GIL 版 3.15 也会查找 `.abi3t.so`）；GIL 版 3.15 也能构建。
* **wheel 标签默认是 PEP 803 双标签 `cp315-abi3.abi3t`**：pip 会把它提供给 3.15t，也会在 GIL 版 3.15 上优先于 `cp312-abi3` 选它
  （`cp315-abi3` 的优先级更高）。若只想给 3.15t 用，设 `NODEBRIDGE_ABI3T_TAG=abi3t`（单标签 `cp315-abi3t`）。

abi3t 下的源码差异（`src/nodebridge.cc`，按 `Py_LIMITED_API >= 0x030F0000` 选择）：
* 用 PEP 793 的 `PyModExport_nodebridge()` 导出钩子返回 `PySlot[]`（含必需的 `Py_mod_abi`/`PyABIInfo`、`Py_mod_name`、
  `Py_mod_state_size` 等），没有静态 `PyModuleDef`、没有 `PyInit_`；abi3 下仍是 `PyInit_nodebridge` + `PyModuleDef_Init`。
* `Py_mod_gil = Py_MOD_GIL_NOT_USED`：导入后 3.15t 不会重新开启 GIL（靠上面的桥接锁保证安全）。
* `PyObject` 不透明：实例数据按 PEP 697（负 basicsize + `PyObject_GetTypeData()`，偏移缓存）访问，见“设计”。

```bat
py -3.15t -m pip install .                 :: auto -> cp315-abi3.abi3t
set NODEBRIDGE_ABI=abi3t& py -3.15 -m build   :: GIL 版 3.15 也可构建 abi3t wheel
set NODEBRIDGE_ABI=abi3-310& py -3.14 -m build  :: 用新 Python 构建 cp310-abi3 wheel
```
注意：不要在代码里使用 `s#`/`y#` 这类 `#` 格式——用 ≥3.13 的头文件编 3.10 Limited API 时，3.10–3.12 运行时会报
`PY_SSIZE_T_CLEAN macro must be defined for '#' formats`。

需要 Python ≥ 3.10、C++20 编译器，以及 **libnode**（node 的库形式，不是 node 可执行文件）。查找逻辑见
`find_node.py`（`python find_node.py` 可查看将使用哪个库）。

### Windows（必须源码编译 DLL 版 Node）

官方安装包只有 node.exe，没有可链接的库，所以要源码编译出 `libnode.dll`（约 90 MB）+ `libnode.lib`：

```bat
git clone --branch v24.x https://github.com/nodejs/node C:\Users\<you>\node24
cd C:\Users\<you>\node24
vcbuild.bat release x64 dll          :: 需要 VS2022 C++ 工作负载 + ClangCL、Python、NASM

cd C:\Users\<you>\node_python_bridge
set NODE_SOURCE_DIR=C:\Users\<you>\node24     :: 可选：~/node24、~/node 等位置会被自动发现
python compile.py                    :: = python setup.py build_ext --inplace
python test\test_interpreter.py -v  :: 若当前环境已能 import nodebridge（例如刚 pip install 的 wheel），测试会用那个副本，而不是强行改 PYTHONPATH 指向 src/
```

```bat
pip install .                        :: 安装到当前环境（默认“链接”模式，见下）
pip install -e .                     :: 可编辑安装
```

#### `NODEBRIDGE_BUNDLE_RUNTIME`（仅 Windows）：libnode.dll 是链接还是打包

Windows 上 Node.js 官方没有 DLL，所以只有 Windows 的 wheel 才需要把 libnode 一起带上。`libnode.dll` 约 90 MB，
本地开发时没必要每次复制，由环境变量 `NODEBRIDGE_BUNDLE_RUNTIME` 控制：

| 值 | 行为 | 用途 |
| --- | --- | --- |
| 未设置 / `0`（默认） | **不复制** libnode.dll。`python compile.py` / `build_ext --inplace` / `pip install -e .` 在 `src/nodebridge/` 创建指向 `<node源码>\out\Release\libnode.dll` 的文件链接（优先符号链接，没有权限时退回硬链接，都不行则不建文件）；`pip install .` / `pip wheel .` 的 wheel 里不含 DLL。两种情况都会生成 `nodebridge/_node_runtime.py` 记录 libnode 所在目录，导入时用 `os.add_dll_directory()` 注册。这样的 wheel 只能在构建它的机器上、且 Node 源码目录没移动时使用。 | 本地开发 |
| `1` | 把 `libnode.dll` **复制进 wheel**，自包含。 | Windows CI、发布 |

旧变量 `NODEBRIDGE_BUNDLE_LIBNODE=1` 仍是它的别名。**Linux/macOS 上这个变量被忽略**（构建时会打印提示）：那里永远不打包 libnode。

```bat
set NODEBRIDGE_BUNDLE_RUNTIME=1
python -m build                      :: 得到自带 libnode.dll 的 wheel
```

#### 预编译的 Windows libnode

源码编译 Node 要 1–2 小时。Windows 上若未设置 `NODE_SOURCE_DIR` / `NODE_LIBRARY`，且本地也没有可用的 shared
源码树，`setup.py` / `find_node.py` 会自动从 [Locked-chess-official/windows_node_build](https://github.com/Locked-chess-official/windows_node_build/releases)
下载对应架构的预编译包（默认标签 **v26.14.0**，已发布且校验过）。URL 形如：

`https://github.com/<repo>/releases/download/<tag>/libnode-win-<arch>.zip`

其中 `<tag>` 为 `v` + Node 版本（`26.14.0` 和 `v26.14.0` 均可），`<arch>` 为 `x64` / `arm64` / `x86`（**x86 只在 Node ≤ 22 的 release 里有**）。
压缩包是裁剪后的 Node 目录（无顶层文件夹）：`src/*.h`、`deps/v8/include`、`deps/uv/include`、`config.gypi`、`BUILD-INFO.json`、
`out/Release/libnode.dll`、`out/Release/libnode.lib`、`deps/npm`（供 `python -m nodebridge npm` 使用）。
每个 zip 旁有 `<asset>.sha256`（格式 `hash  文件名`，上传成功的标记）；未设置 `NODEBRIDGE_LIBNODE_SHA256` 时按它校验。

默认标签钉在已知可用的 `v26.14.0`，避免 CI / 本地构建被“最新 release”突然换版本或尚未传完的包打断；需要更新时设置 `NODEBRIDGE_LIBNODE_TAG`，或设为 `latest` 走 GitHub API 选最新已完成的 release。

| 环境变量 | 含义 |
| --- | --- |
| `NODEBRIDGE_LIBNODE_URL` | 压缩包 URL（https / file://）或本地路径；设置后不再按仓库/标签拼接 |
| `NODEBRIDGE_LIBNODE_REPO` | `owner/name`，默认 `Locked-chess-official/windows_node_build` |
| `NODEBRIDGE_LIBNODE_TAG` | release 标签（默认 **v26.14.0**；可写 `26.14.0` 或 `latest`） |
| `NODEBRIDGE_LIBNODE_ARCH` | `x64` / `arm64` / `x86`。未设置时依次看 `VSCMD_ARG_TGT_ARCH`、`_PYTHON_HOST_PLATFORM`、当前 Python 的平台（AMD64→x64，ARM64→arm64，x86/win32→x86） |
| `NODEBRIDGE_LIBNODE_ASSET` | 资源名，默认 `libnode-win-<arch>.zip` |
| `NODEBRIDGE_LIBNODE_SHA256` | 可选，覆盖 sidecar 的校验值 |
| `NODEBRIDGE_LIBNODE_PDB` | `1` 时额外下载 `libnode-win-<arch>-pdb.zip`（默认关闭） |
| `NODEBRIDGE_FETCH_LIBNODE` | `1` 强制拉取（即使本地已有源码树）；`0` 禁止自动拉取 |
| `GITHUB_TOKEN` / `GH_TOKEN` | 可选，给 API（及下载）加鉴权，避免限流 |

未设置 `NODE_SOURCE_DIR` / `NODE_LIBRARY` 时，Windows 下会把包缓存并解压到 `build/libnode-prebuilt/<tag>-<arch>/`，再作为 `NODE_SOURCE_DIR`。也可手动运行：

```bat
python tools/fetch_libnode.py --tag v26.14.0 --arch x64
python tools/fetch_libnode.py --tag v26.14.0 --arch arm64 --download-only --dest libnode-win-arm64.zip
```

CI 的 `libnode.yml` 默认使用同一仓库和 `v26.14.0`；仓库变量 `NODEBRIDGE_LIBNODE_REPO` / `NODEBRIDGE_LIBNODE_TAG` 可覆盖。若要强制走源码编译，调用时传 `use_prebuilt: false`。

### Linux / macOS（不打包 libnode，运行时链接系统库）

这两个平台不打包 libnode：扩展直接链接系统里的共享库 `libnode`，运行时由动态加载器找到它。

* Debian/Ubuntu：`sudo apt install libnode-dev`（Debian 13 是 Node 20.19，`libnode.so.115`；Ubuntu 24.04 只有 Node 18）
* macOS：Homebrew 的 `node`（2025-11 起带 `libnode.<ABI>.dylib` 和头文件）：`brew install node`
* 或自己编译：`./configure --shared && make -j`，然后 `NODE_SOURCE_DIR=<源码目录>`

构建时的查找顺序：`NODE_LIBRARY`(+`NODE_INCLUDE_DIR`) → `NODE_SOURCE_DIR/out/Release` → pkg-config → 库目录扫描
（`node` 所在前缀、Homebrew、`/usr/local/lib`、`/usr/lib/<multiarch>`、`ldconfig -p`）。`python find_node.py` 可查看将使用哪个库。
头文件按 `NODE_MODULE_VERSION` 与库的 soname 匹配。

```sh
sudo apt install libnode-dev
python3 compile.py
python3 test/test_interpreter.py -v  # 若已能 import nodebridge（已安装的 wheel），测试用那个副本，不强制 src/
```

**运行时怎么找到 libnode**：扩展记录了依赖的 soname（如 `libnode.so.115`）。若库在非标准位置，设置
`NODE_DLL_PATH`（库文件或所在目录）、`NODE_LIBRARY`、`NODE_SOURCE_DIR`（取 `out/Release`），或 `LD_LIBRARY_PATH` / `DYLD_LIBRARY_PATH`。
`import nodebridge` 失败时，`__init__.py` 会预加载这些位置（以及构建时的位置、Homebrew、`/usr/local/lib`）并重试；仍失败则给出明确的
错误信息：需要的库名、构建时的 Node 版本/ABI、已搜索的目录和解决办法。
**wheel 注意**：在这些平台构建的 wheel 依赖同样 ABI 的 libnode（`libnode.so.<NODE_MODULE_VERSION>`），换了 Node 主版本就要重新构建，
因此对外分发更推荐从 sdist 安装；CI 产出的 Linux/macOS wheel 仅适用于库匹配的系统。

## Node 调用 Python（`pybridge`，node-gyp）

`src/pybridge.cc` / `src/pywrapper.cc` 只使用 **Python Limited API**（`Py_LIMITED_API=0x030A0000`，稳定 ABI，最低 CPython 3.10），
Windows 下链接 `python3.lib` / 依赖 `python3.dll`，因此同一个 `pybridge.node` 可配合任意 CPython ≥ 3.10 使用
（运行时 `python3.dll` 与 `python3XY.dll` 需在 DLL 搜索路径中）。最低版本定义在 `get_python_config.py`
（`LIMITED_API_VERSION`）和 `include/pywrapper.h`，两处需同步。

**嵌入 free-threaded Python（3.15t+）**：用 3.15t 运行 node-gyp 时，`get_python_config.py` 自动给出 abi3t 的宏
（`Py_LIMITED_API=Py_TARGET_ABI3T=0x030F0000`），并链接 `python3t.lib`（→ `python3t.dll`，Windows）或
`libpython3.15t`（POSIX）；也可用 `PYBRIDGE_ABI=abi3|abi3t` 强制（abi3 + free-threaded 会报错；3.13t/3.14t 没有 Limited API，
不支持）。注意嵌入方链接的是“运行时库”，所以一个 `pybridge.node` 只能配合与它链接的那一类运行时（GIL 版用
`python3.dll`，free-threaded 版用 `python3t.dll`）。pybridge 只在 Node 主线程调用 Python（用 `PyGILState_Ensure`），
free-threaded 嵌入的意义在于 Python 侧自己开的线程可以真正并行；对 JS→Python 调用本身没有加速。

```bat
npm install                          :: = node-gyp rebuild
```

运行时注意：
* Windows + Python ≤ 3.10（大致 < 3.11）时，嵌入的解释器无法从 `python3.dll` 位置推断安装目录，需要设置
  `PYTHONHOME=<Python 安装目录>`（3.14 实测不需要）；CI 中统一设置了。
* Linux 下 node 以 `RTLD_LOCAL` 加载插件，`pywrapper.cc` 会在 `Py_Initialize` 前把 libpython 提升为
  `RTLD_GLOBAL`，否则 `math`、`_decimal`、`ctypes` 等 C 扩展模块会报 `undefined symbol`。

## 编辑器：clangd（VS Code）

仓库里有两类编译单元，编译参数不同（`setup.py` 编 `nodebridge.cc`/`nodewrapper.cc`，`binding.gyp` 编
`pybridge.cc`/`pywrapper.cc`），所以 clangd 需要一份 `compile_commands.json`。它由脚本生成（已 gitignore），
参数直接取自真实构建所用的代码（`find_node.py`、`get_python_config.py`、node-gyp 缓存、node-addon-api）：

```
npm install                                  # 提供 node-addon-api（pybridge 一侧需要）
python tools/gen_compile_commands.py         # 用"当前 python"的头文件；--python-include 可指定别的
python tools/gen_compile_commands.py --abi abi3-310   # PyObject_HEAD 布局 / abi3-312（PEP 697）/ abi3t（PyModExport_，需 3.15+ 头文件）
```

* nodebridge 一侧：Python 头 + `Py_LIMITED_API=0x030A0000`、Node/V8/libuv 头（`NODE_SOURCE_DIR` 等环境变量，
  与 `pip install` 相同）、V8 defines、`build/gen/nodebridge_js.h`（缺失时自动生成）。
* pybridge 一侧：Python 头、`node-addon-api`、node-gyp 缓存里的 Node 头（找不到则用上面找到的 Node）、
  `NAPI_DISABLE_CPP_EXCEPTIONS`、`Py_LIMITED_API`。
* Windows 用 `clang-cl` 驱动（MSVC 风格 `/std:c++20 /Zc:__cplusplus /EHsc` 与 `x86_64-pc-windows-msvc` 目标，
  MSVC STL / Windows SDK 由 clangd 从已安装的 Visual Studio 自动找到）；Linux/macOS 用 `clang++ -std=c++20 -fPIC`。
* `--abi auto|abi3|abi3-310|abi3-312|abi3t`（默认取 `NODEBRIDGE_ABI`，否则 auto：free-threaded → abi3t，Python ≥ 3.12 → abi3-312，否则 abi3-310；
  只影响 nodebridge 一侧，pybridge 一侧始终是 3.10 abi3，free-threaded 时为 abi3t）。
* 可选参数：`--node-source`、`--node-include`、`--addon-api`、`--compiler`、`-o`；环境变量 `NODE_ADDON_API_DIR`、
  `NODE_GYP_DEVDIR`。换 Python / Node 版本后重新运行即可。
* `.clangd` 已入库，只指向 `compile_commands.json`（`CompilationDatabase: .`）。VS Code 里装 clangd 扩展即可；
  建议把 `C_Cpp.intelliSenseEngine` 设为 `disabled`，避免与 cpptools 冲突。
* 命令行自检：`clangd --check=src/nodebridge.cc`（或 `clang-tidy -p . src/nodebridge.cc`）。
## CI（`.github/workflows/`）

只有 Windows 需要自己准备 libnode；Linux/macOS 直接用系统库（Debian 的 `libnode-dev`、Homebrew 的 `node`）。

| 工作流 | 内容 |
| --- | --- |
| `libnode.yml` | 可复用工作流，仅 Windows：默认从 `Locked-chess-official/windows_node_build` 下载 `v26.14.0` 的 `libnode-win-<arch>.zip`（可用输入 `prebuilt_url` / `prebuilt_repo` / `prebuilt_tag` 或仓库变量 `NODEBRIDGE_LIBNODE_REPO` / `_TAG` 覆盖；`use_prebuilt: false` 则回退到 `vcbuild.bat release <arch> dll` 源码编译并按 `node_ref` 缓存）。上传裁剪后的目录（头文件 + `config.gypi` + `libnode.dll/.lib` + `deps/npm`）作为 artifact `libnode-windows`，供 `NODE_SOURCE_DIR` 使用。 |
| `tests.yml` | 两边都测：`nodebridge`（`compile.py` + `test_interpreter.py` + `test_main.py` + `python_test.py` + `pip install .` 冒烟）：Windows（自建 libnode；Py 3.10/3.11/3.12/3.14/3.15/3.15t，另有 3.14 + `abi3-310` 即 cp310 模块跑在新解释器上）、Linux（`debian:trixie` + `libnode-dev`，uv 装 Python，同样的矩阵；3.15t 之后再用 GIL 版 3.15 加载同一个 abi3t 模块）、macOS（`brew install node`，Py 3.10/3.12/3.14，**实验性**，`continue-on-error`）；`pybridge`（`npm install` = node-gyp + `npm test` + C 扩展冒烟）：三平台 × Py 3.10/3.14/3.15t。 |
| `wheels.yml` | 每个平台构建 `cp310-abi3`（3.10 构建）、`cp312-abi3`（3.12 构建）和 `cp315-abi3.abi3t`（3.15t 构建，仅 Windows/Linux）三种 wheel：Windows（`NODEBRIDGE_BUNDLE_RUNTIME=1`，libnode.dll 随包）；Linux（`debian:trixie` + `libnode-dev`，**不打包** libnode，`auditwheel repair --exclude 'libnode.so.*'`）；macOS（Homebrew libnode，不打包，实验性，只有两种 abi3）。用 `check_wheel.py` 检查标签/内容（第三个参数 `abi3-310`/`abi3-312`/`abi3t`），再装进新 venv 冒烟。`resolve-windows` / `resolve-linux`：把同平台的三个 wheel 放进同一个目录，在 3.10/3.11/3.12/3.14/3.15/3.15t 上 `pip install --no-index --find-links`，校验选中的标签与模块（3.10/3.11→cp310，3.12–3.14→cp312，3.15 与 3.15t→abi3t；`NODEBRIDGE_EXPECT_LIMITED`）。 |

Linux/macOS wheel 依赖同 ABI 的系统 libnode（见上文），Windows wheel 自包含。
