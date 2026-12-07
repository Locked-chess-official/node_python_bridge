#include "pywrapper.h"
#include <iostream>
#include <sstream>
#include <napi.h>
#ifndef _WIN32
#include <dlfcn.h>
#endif

PyBridge::PyBridge() : next_handle_(1) {
#ifndef _WIN32
    // node dlopen()s this addon with RTLD_LOCAL, so libpython's symbols are not
    // visible to the C extension modules Python loads later (math, _decimal,
    // _ctypes, ... are not linked against libpython on Linux) -> "undefined
    // symbol: PyExc_ValueError". Promote libpython to RTLD_GLOBAL first.
    Dl_info info;
    if (dladdr(reinterpret_cast<void*>(&Py_Initialize), &info) && info.dli_fname) {
        dlopen(info.dli_fname, RTLD_NOW | RTLD_GLOBAL | RTLD_NOLOAD);
    }
#endif
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
}

PyBridge::~PyBridge() {
    // 释放所有 handles
    handles_.clear();
    if (Py_IsInitialized()) {
        Py_Finalize();
    }
}

PyObject* PyBridge::run_code_get_locals(const std::string& code, const std::string& filename) {
    PyGILState_STATE gstate = PyGILState_Ensure();

    PyObject* globals = PyDict_New(); // new ref
    PyObject* locals = PyDict_New();  // new ref

    // fill globals with builtins
    PyObject* builtins = PyEval_GetBuiltins(); // borrowed
    PyDict_SetItemString(globals, "__builtins__", builtins);

    // PyRun_StringFlags is not in the Limited API: compile, then evaluate.
    PyObject* code_obj = Py_CompileString(code.c_str(),
                                          filename.empty() ? "<string>" : filename.c_str(),
                                          Py_file_input); // new ref
    PyObject* res = code_obj ? PyEval_EvalCode(code_obj, globals, locals) : nullptr;
    Py_XDECREF(code_obj);
    if (!res) {
        PyErr_Print();
        Py_XDECREF(res);
        PyGILState_Release(gstate);
        Py_DECREF(globals);
        Py_DECREF(locals);
        return nullptr;
    }
    Py_DECREF(res);

    // return locals (new ref), caller must DECREF
    PyGILState_Release(gstate);
    Py_DECREF(globals);
    return locals;
}

PyObject* PyBridge::get_top_level_objects(PyObject* locals_dict) {
    if (!PyDict_Check(locals_dict)) return nullptr;
    PyObject* keys = PyDict_Keys(locals_dict); // new ref: list
    PyObject* out = PyDict_New();
    Py_ssize_t n = PyList_Size(keys);
    for (Py_ssize_t i = 0; i < n; ++i) {
        PyObject* k = PyList_GetItem(keys, i); // borrowed
        const char* name = PyUnicode_AsUTF8AndSize(k, nullptr);
        if (!name) continue;
        PyObject* v = PyDict_GetItem(locals_dict, k); // borrowed
        if (!v) continue;
        // store v into out (INCREF)
        Py_INCREF(v);
        PyDict_SetItemString(out, name, v);
    }
    Py_DECREF(keys);
    return out;
}

py_handle_t PyBridge::register_object(PyObject* pyobj) {
    if (!pyobj) return 0;
    py_handle_t h = next_handle_++;
    handles_[h] = std::make_unique<PyObjectHandle>(pyobj);
    return h;
}

PyObject* PyBridge::get_object(py_handle_t h) {
    auto it = handles_.find(h);
    if (it == handles_.end()) return nullptr;
    return it->second->obj;
}

void PyBridge::release_object(py_handle_t h) {
    handles_.erase(h);
}

bool PyBridge::py_to_basic(PyObject* obj, std::string& out) {
    if (obj == Py_None) {
        out = "null";
        return true;
    } else if (PyBool_Check(obj)) {
        out = (obj == Py_True) ? "true" : "false";
        return true;
    } else if (PyLong_Check(obj)) {
        long long v = PyLong_AsLongLong(obj);
        std::ostringstream ss;
        ss << v;
        out = ss.str();
        return true;
    } else if (PyFloat_Check(obj)) {
        double d = PyFloat_AsDouble(obj);
        std::ostringstream ss;
        ss << d;
        out = ss.str();
        return true;
    } else if (PyUnicode_Check(obj)) {
        const char* s = PyUnicode_AsUTF8AndSize(obj, nullptr);
        if (!s) return false;
        // naive JSON string escape
        std::string esc;
        for (const char* p = s; *p; ++p) {
            char c = *p;
            if (c == '\"') esc += "\\\"";
            else if (c == '\\') esc += "\\\\";
            else esc += c;
        }
        out = std::string("\"") + esc + std::string("\"");
        return true;
    } else if (PyList_Check(obj) || PyTuple_Check(obj)) {
        std::ostringstream ss;
        ss << "[";
        Py_ssize_t n = PySequence_Size(obj);
        for (Py_ssize_t i=0;i<n;++i){
            if (i) ss << ",";
            PyObject* item = PySequence_GetItem(obj, i); // new ref
            std::string s;
            if (!py_to_basic(item, s)) s = "null";
            ss << s;
            Py_DECREF(item);
        }
        ss << "]";
        out = ss.str();
        return true;
    } else if (PyDict_Check(obj)) {
        std::ostringstream ss;
        ss << "{";
        PyObject *key, *value;
        Py_ssize_t pos = 0;
        bool first = true;
        while (PyDict_Next(obj, &pos, &key, &value)) {
            if (!PyUnicode_Check(key)) continue;
            const char* k = PyUnicode_AsUTF8AndSize(key, nullptr);
            if (!k) continue;
            if (!first) ss << ",";
            first = false;
            ss << "\"" << k << "\":";
            std::string s;
            if (!py_to_basic(value, s)) s = "null";
            ss << s;
        }
        ss << "}";
        out = ss.str();
        return true;
    }
    return false;
}
