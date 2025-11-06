#include "pywrapper.h"
#include <iostream>
#include <sstream>
#include <napi.h>

PyBridge::PyBridge() : next_handle_(1) {
    if (!Py_IsInitialized()) {
        Py_Initialize();
    }
    // 如果需要线程支持：初始化线程支持（PyEval_InitThreads 可安全重复调用）
    PyEval_InitThreads();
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

    PyObject* res = PyRun_StringFlags(code.c_str(), Py_file_input, globals, locals, nullptr);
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
        const char* name = PyUnicode_AsUTF8(k);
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
        const char* s = PyUnicode_AsUTF8(obj);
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
            const char* k = PyUnicode_AsUTF8(key);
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
