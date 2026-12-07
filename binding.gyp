{
  # Node -> Python addon. Built against the Python Limited API (stable ABI):
  # Py_LIMITED_API comes from get_python_config.py (3.10), Windows links
  # python3.lib (-> python3.dll), so one pybridge.node works with any CPython >= 3.10.
  # Free-threaded 3.15t+: abi3t (PEP 803) + python3t.lib (-> python3t.dll).
  "targets": [
    {
      "target_name": "pybridge",
      "sources": [ "src/pybridge.cc", "src/pywrapper.cc" ],
      "include_dirs": [
        "<!(python get_python_config.py include)",
        "<(DEPTH)/node_modules/node-addon-api",
        "<(DEPTH)/include"
      ],
      "cflags!": [ "-fno-exceptions" ],
      "cflags_cc!": [ "-fno-exceptions" ],
      "conditions": [
        ["OS=='win'", {
          "libraries": [ "<!(python get_python_config.py lib)" ],
          "msvs_settings": { "VCCLCompilerTool": { "ExceptionHandling": 1 } }
        }, {
          # -L<libdir> -lpython3.X (+ rpath so libpython is found at run time)
          "libraries": [ "<!@(python get_python_config.py lib)" ],
          "ldflags": [ "<!@(python get_python_config.py rpath)" ]
        }],
        ["OS=='linux'", {
          "libraries": [ "-ldl" ]
        }],
        ["OS=='mac'", {
          "xcode_settings": {
            "GCC_ENABLE_CPP_EXCEPTIONS": "YES",
            "OTHER_LDFLAGS": [ "<!@(python get_python_config.py rpath)" ]
          }
        }]
      ],
      # Py_LIMITED_API (+ Py_TARGET_ABI3T for a free-threaded 3.15t, PYBRIDGE_ABI)
      "defines": [ "NAPI_DISABLE_CPP_EXCEPTIONS", "<!@(python get_python_config.py defines)" ],
      "dependencies": []
    }
  ]
}
