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
#include <mutex>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <memory>
#include <vector>

#include "nodebridge_owner.h"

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

// Attaches the calling thread to the Python interpreter that serves a Node.js environment
// for the scope's lifetime; every Python API call of the addon runs inside one.
//  Both cases attach with PyGILState_Ensure() / PyGILState_Release() (the main interpreter).
//  * owner != nullptr (environment created by nodebridge, see nodebridge_owner.h): the owner
//    record counts the callback as in flight (begin_callback) and refuses it (ok() == false)
//    once that interpreter is finalized / finalizing -- then Python must not be touched.
//  * owner == nullptr (pybridge loaded by a plain node process): attaches only if Python is
//    initialized.
class PyAttach {
public:
    explicit PyAttach(nodebridge_owner* owner);
    ~PyAttach();
    bool ok() const { return ok_; }
    PyAttach(const PyAttach&) = delete;
    PyAttach& operator=(const PyAttach&) = delete;
private:
    nodebridge_owner* owner_;
    PyGILState_STATE gil_ = PyGILState_UNLOCKED;
    bool ok_ = false;
};

// Text of the current Python exception ("TypeName: message"); clears it.
std::string FetchPythonError();

// Python references held by an in-flight proxy.callAsync (see CallWorker in pybridge.cc).
struct PyWorkerRefs {
    PyObject* fn = nullptr;
    PyObject* args = nullptr;
    PyObject* result = nullptr;
};

// Every strong Python reference pybridge holds for one Node.js environment. Shared between the
// PyBridge and, in a nodebridge environment, the owning interpreter's close hook: when that
// interpreter exits, the hook (attached, interpreter alive) releases everything still held and
// marks the store released; later JS use fails before reaching Python (begin_callback() fails), and
// nothing here is DECREF'd twice -- references are always moved out under `mu` before they are
// released, and released ones are never put back.
struct PyRefStore {
    std::mutex mu;
    bool released = false;                                // by the close hook
    std::unordered_map<py_handle_t, PyObject*> handles;   // proxies' objects (strong refs)
    std::unordered_set<PyWorkerRefs*> workers;            // in-flight callAsync
    std::vector<PyObject*> orphans;                       // refs a worker could not release

    // Move every reference out (and mark released if `close`); caller DECREFs them attached.
    std::vector<PyObject*> TakeAll(bool close);
    // Close hook (nodebridge_owner.h): data is a heap std::shared_ptr<PyRefStore>*.
    static void CloseHook(void* data);
};

// One per Node.js environment (napi instance data).
class PyBridge {
public:
    // owner: the environment's nodebridge owner record (one reference acquired through
    // nodebridge_owner_acquire, dropped with `release`), or nullptr for a plain node process
    // (then the first bridge initializes Python if needed and finalizes it again when the
    // last bridge goes away on the same thread).
    PyBridge(nodebridge_owner* owner, nodebridge_owner_release_fn release);
    ~PyBridge();

    nodebridge_owner* owner() const { return owner_; }
    PyRefStore& store() { return *store_; }

    // run Python code from string, return locals dict (new ref). Caller is attached
    // (PyAttach); on error the Python exception is left set.
    PyObject* run_code_get_locals(const std::string& code, const std::string& filename="");

    // get top-level objects from locals dict (new ref)
    PyObject* get_top_level_objects(PyObject* locals_dict);

    // The handle functions and the worker functions below are called attached (PyAttach ok),
    // except ParkWorker.
    py_handle_t register_object(PyObject* pyobj);   // adds a reference
    PyObject* get_object(py_handle_t h);            // borrowed, nullptr if unknown/released
    void release_object(py_handle_t h);
    void AddWorker(PyWorkerRefs* w);
    void DropWorker(PyWorkerRefs* w);               // remove and DECREF what it still holds
    // Not attached (the interpreter is closed / closing): remove the worker and hand what it
    // still holds to the close hook (or leak it if the hook already ran: the interpreter
    // is gone).
    void ParkWorker(PyWorkerRefs* w);

    // help function: convert basic Python types to JSON string
    bool py_to_basic(PyObject* obj, /*out*/ std::string& out);
private:
    std::shared_ptr<PyRefStore> store_;
    std::shared_ptr<PyRefStore>* hook_data_ = nullptr;  // registered close hook's data
    py_handle_t next_handle_;
    nodebridge_owner* owner_;
    nodebridge_owner_release_fn release_owner_;
    bool owns_python_ = false;          // this bridge called Py_Initialize
    PyThreadState* main_ts_ = nullptr;  // ... and detached its thread state afterwards
    std::thread::id init_thread_;
};

#endif // PYWRAPPER_H
