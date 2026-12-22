#include "pywrapper.h"
#include <iostream>
#include <cstring>
#include <mutex>
#include <sstream>
#include <napi.h>
#ifndef _WIN32
#include <dlfcn.h>
#endif

PyAttach::PyAttach(nodebridge_owner* owner) : owner_(owner) {
    // Inside nodebridge: count the callback first (fails once the interpreter is closed), so
    // the interpreter cannot start tearing down while this thread uses Python.
    if (owner_ && owner_->begin_callback(owner_) != 0) return;
    if (owner_ || Py_IsInitialized()) {
        gil_ = PyGILState_Ensure();  // the main interpreter
        ok_ = true;
    }
}

PyAttach::~PyAttach() {
    if (!ok_) return;
    PyGILState_Release(gil_);
    if (owner_) owner_->end_callback(owner_);
}

std::string FetchPythonError() {
    if (!PyErr_Occurred()) return "unknown error";
#if defined(Py_LIMITED_API) && Py_LIMITED_API + 0 >= 0x030C0000
    PyObject* value = PyErr_GetRaisedException();
    PyObject* type = value ? reinterpret_cast<PyObject*>(Py_TYPE(value)) : nullptr;
    Py_XINCREF(type);
#else
    PyObject *type = nullptr, *value = nullptr, *tb = nullptr;
    PyErr_Fetch(&type, &value, &tb);
    PyErr_NormalizeException(&type, &value, &tb);
    Py_XDECREF(tb);
#endif
    std::string out;
    if (type) {
        PyObject* name = PyObject_GetAttrString(type, "__name__");
        const char* s = name ? PyUnicode_AsUTF8AndSize(name, nullptr) : nullptr;
        out = s ? s : "Exception";
        Py_XDECREF(name);
    }
    if (value) {
        PyObject* str = PyObject_Str(value);
        const char* s = str ? PyUnicode_AsUTF8AndSize(str, nullptr) : nullptr;
        if (s && *s) out += std::string(out.empty() ? "" : ": ") + s;
        Py_XDECREF(str);
    }
    Py_XDECREF(type);
    Py_XDECREF(value);
    PyErr_Clear();
    return out.empty() ? "unknown error" : out;
}

namespace {
std::mutex g_standalone_mu;
int g_standalone_bridges = 0;  // live bridges without an owner record
}  // namespace

std::vector<PyObject*> PyRefStore::TakeAll(bool close) {
    std::vector<PyObject*> out;
    std::lock_guard<std::mutex> lock(mu);
    if (close) released = true;
    for (auto& kv : handles) out.push_back(kv.second);
    handles.clear();
    for (PyWorkerRefs* w : workers) {
        for (PyObject** slot : {&w->fn, &w->args, &w->result}) {
            if (*slot) out.push_back(*slot);
            *slot = nullptr;
        }
    }
    out.insert(out.end(), orphans.begin(), orphans.end());
    orphans.clear();
    return out;
}

void PyRefStore::CloseHook(void* data) {
    // Called by nodebridge attached to the owning interpreter, after every in-flight callback
    // has finished and before the interpreter is torn down.
    auto* sp = static_cast<std::shared_ptr<PyRefStore>*>(data);
    std::vector<PyObject*> refs = (*sp)->TakeAll(/*close=*/true);
    for (PyObject* o : refs) Py_DECREF(o);  // may run finalizers: nothing is locked here
    delete sp;
}

PyBridge::PyBridge(nodebridge_owner* owner, nodebridge_owner_release_fn release)
    : store_(std::make_shared<PyRefStore>()), next_handle_(1), owner_(owner),
      release_owner_(release) {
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
    // Inside nodebridge the owning interpreter is running already and is never initialized
    // or finalized from here. Release what we hold when it exits (see PyRefStore).
    if (owner_) {
        hook_data_ = new std::shared_ptr<PyRefStore>(store_);
        if (owner_->add_close_hook(owner_, &PyRefStore::CloseHook, hook_data_) != 0) {
            delete hook_data_;  // already closed: nothing can be attached, nothing is held
            hook_data_ = nullptr;
        }
        return;
    }
    std::lock_guard<std::mutex> lock(g_standalone_mu);
    if (!Py_IsInitialized()) {
        Py_Initialize();
        // Detach, so PyAttach (PyGILState_Ensure) works the same on every thread
        // (environment threads, libuv threadpool for callAsync).
        main_ts_ = PyEval_SaveThread();
        owns_python_ = true;
        init_thread_ = std::this_thread::get_id();
    }
    ++g_standalone_bridges;
}

PyBridge::~PyBridge() {
    {
        PyAttach py(owner_);
        if (py.ok()) {
            std::vector<PyObject*> refs = store_->TakeAll(/*close=*/false);
            for (PyObject* o : refs) Py_DECREF(o);
            // Not closed while we are attached, so the hook has not run: take it back.
            if (hook_data_ && owner_->remove_close_hook(owner_, &PyRefStore::CloseHook, hook_data_))
                delete hook_data_;
        }
        // else: the owning interpreter is closed. Its close hook has released (or, if it is
        // still running on the closing thread, is releasing) everything in store_ and frees
        // hook_data_; the hook keeps store_ alive through its own shared_ptr.
        hook_data_ = nullptr;
    }
    if (owner_) {
        if (release_owner_) release_owner_(owner_);
        return;
    }
    std::lock_guard<std::mutex> lock(g_standalone_mu);
    --g_standalone_bridges;
    // Finalize only the runtime this addon started, once no other environment (worker
    // thread) uses it, on the thread that initialized it.
    if (owns_python_ && g_standalone_bridges == 0 && Py_IsInitialized() &&
        init_thread_ == std::this_thread::get_id()) {
        PyEval_RestoreThread(main_ts_);
        Py_Finalize();
    }
}

PyObject* PyBridge::run_code_get_locals(const std::string& code, const std::string& filename) {
    // One namespace for globals and locals, like a module: functions defined by the code
    // see its imports and other top-level names.
    PyObject* globals = PyDict_New(); // new ref
    if (!globals) return nullptr;
    PyObject* locals = globals;
    Py_INCREF(locals);

    // fill globals with builtins
    PyObject* builtins = PyEval_GetBuiltins(); // borrowed
    PyDict_SetItemString(globals, "__builtins__", builtins);
    PyObject* name = PyUnicode_FromString("__pybridge__");
    if (name) {
        PyDict_SetItemString(globals, "__name__", name);
        Py_DECREF(name);
    }

    // PyRun_StringFlags is not in the Limited API: compile, then evaluate.
    PyObject* code_obj = Py_CompileString(code.c_str(),
                                          filename.empty() ? "<string>" : filename.c_str(),
                                          Py_file_input); // new ref
    PyObject* res = code_obj ? PyEval_EvalCode(code_obj, globals, locals) : nullptr;
    Py_XDECREF(code_obj);
    Py_DECREF(globals);
    if (!res) {
        Py_DECREF(locals);
        return nullptr;
    }
    Py_DECREF(res);

    // return locals (new ref), caller must DECREF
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
        if (!name) { PyErr_Clear(); continue; }
        // injected by run_code_get_locals, not defined by the code
        if (strcmp(name, "__builtins__") == 0 || strcmp(name, "__name__") == 0) continue;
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
    std::lock_guard<std::mutex> lock(store_->mu);
    if (store_->released) return 0;  // cannot happen while attached; be defensive
    py_handle_t h = next_handle_++;
    Py_INCREF(pyobj);
    store_->handles[h] = pyobj;
    return h;
}

PyObject* PyBridge::get_object(py_handle_t h) {
    std::lock_guard<std::mutex> lock(store_->mu);
    auto it = store_->handles.find(h);
    return it == store_->handles.end() ? nullptr : it->second;
}

void PyBridge::release_object(py_handle_t h) {
    PyObject* o = nullptr;
    {
        std::lock_guard<std::mutex> lock(store_->mu);
        auto it = store_->handles.find(h);
        if (it == store_->handles.end()) return;
        o = it->second;
        store_->handles.erase(it);
    }
    Py_DECREF(o);  // outside the lock: may run finalizers
}

void PyBridge::AddWorker(PyWorkerRefs* w) {
    std::lock_guard<std::mutex> lock(store_->mu);
    store_->workers.insert(w);
}

void PyBridge::DropWorker(PyWorkerRefs* w) {
    PyObject* refs[3];
    {
        std::lock_guard<std::mutex> lock(store_->mu);
        store_->workers.erase(w);
        refs[0] = w->fn; refs[1] = w->args; refs[2] = w->result;
        w->fn = w->args = w->result = nullptr;
    }
    for (PyObject* o : refs) Py_XDECREF(o);
}

void PyBridge::ParkWorker(PyWorkerRefs* w) {
    std::lock_guard<std::mutex> lock(store_->mu);
    store_->workers.erase(w);
    for (PyObject** slot : {&w->fn, &w->args, &w->result}) {
        if (*slot && !store_->released) store_->orphans.push_back(*slot);
        *slot = nullptr;  // released already: the interpreter is gone, leak
    }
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
        if (v == -1 && PyErr_Occurred()) {
            PyErr_Clear();
            return false;
        }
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
