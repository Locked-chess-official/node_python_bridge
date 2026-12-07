#pragma once

#ifndef PYWRAPPER_H
#define PYWRAPPER_H

// The Node -> Python addon only uses the Python Limited API (stable ABI), so
// one build works with every CPython >= 3.10. binding.gyp defines this too
// (from get_python_config.py); keep the two in sync.
#ifndef Py_LIMITED_API
#define Py_LIMITED_API 0x030A0000
#endif
#include <Python.h>
#include <string>
#include <unordered_map>
#include <memory>

/*
  a simple C++ wrapper around Python C API to manage PyObject* handles
  and provide basic interop functions.
*/

using py_handle_t = long;

struct PyObjectHandle {
    PyObject* obj;
    PyObjectHandle(PyObject* o=nullptr) : obj(o) {
        if (obj) Py_INCREF(obj);
    }
    ~PyObjectHandle() {
        if (obj) Py_DECREF(obj);
    }
    PyObjectHandle(const PyObjectHandle&) = delete;
    PyObjectHandle& operator=(const PyObjectHandle&) = delete;
    PyObjectHandle(PyObjectHandle&& other) noexcept : obj(other.obj) { other.obj = nullptr; }
};

class PyBridge {
public:
    PyBridge();
    ~PyBridge();

    // run Python code from string, return locals dict (new ref)
    PyObject* run_code_get_locals(const std::string& code, const std::string& filename="");

    // get top-level objects from locals dict (new ref)
    PyObject* get_top_level_objects(PyObject* locals_dict);

    // register PyObject* and return handle
    py_handle_t register_object(PyObject* pyobj);

    // get PyObject* from handle
    PyObject* get_object(py_handle_t h);

    // release object handle
    void release_object(py_handle_t h);

    // help function: convert basic Python types to JSON string
    bool py_to_basic(PyObject* obj, /*out*/ std::string& out);
private:
    std::unordered_map<py_handle_t, std::unique_ptr<PyObjectHandle>> handles_;
    py_handle_t next_handle_;
};

#endif // PYWRAPPER_H
