{
  "targets": [
    {
      "target_name": "pybridge",
      "sources": [ "src/pybridge.cc", "src/pywrapper.cc" ],
      "include_dirs": [
        "<!@(python src/get_python_config.py include)",
        "<(DEPTH)/node_modules/node-addon-api",
        "<(DEPTH)/include"
      ],
      "libraries": [
        "<!@(python src/get_python_config.py lib)"
      ],
      "cflags!": [ "-fno-exceptions" ],
      "cflags_cc!": [ "-fno-exceptions" ],
      "conditions": [
        ["OS=='mac'", { "xcode_settings": { "GCC_ENABLE_CPP_EXCEPTIONS": "YES" } }],
        ["OS=='win'", { "msvs_settings": { "VCCLCompilerTool": { "ExceptionHandling": 1 }}}]
      ],
      "defines": [ "NAPI_DISABLE_CPP_EXCEPTIONS" ],
      "dependencies": []
    }
  ]
}