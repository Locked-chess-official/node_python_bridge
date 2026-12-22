// pybridge: Node.js -> Python addon (runPython + proxies for Python objects).
//
// One PyBridge per Node.js environment (napi instance data). Every Python API call runs inside
// a PyAttach scope. In an environment created by nodebridge (Python -> Node.js) the
// environment carries a nodebridge_owner record (include/nodebridge_owner.h). Callbacks attach
// with PyGILState_Ensure (the main interpreter, the only one nodebridge runs in); the owner
// record counts them as in flight and makes them fail with a JS exception once that
// interpreter is finalized. In a plain node process pybridge embeds Python itself and
// attaches with PyGILState_Ensure.
#include <napi.h>
#include <cstdint>
#include <string>
#include "pywrapper.h"

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#else
#include <dlfcn.h>
#if defined(__APPLE__)
#include <mach-o/dyld.h>
#else
#include <link.h>
#endif
#endif

namespace {

const char kClosedMessage[] =
    "the Python interpreter that owns this Node.js environment has been finalized";

PyBridge* Bridge(const Napi::Env& env) { return env.GetInstanceData<PyBridge>(); }

// nodebridge's exported owner-registry functions, if the nodebridge extension module is loaded
// in this process (it is whenever an environment was created by nodebridge). Looked up by name
// in every loaded module, because the extension's file name depends on the Python version.
struct NodebridgeApi {
    nodebridge_owner_acquire_fn acquire = nullptr;
    nodebridge_owner_release_fn release = nullptr;
};

#if defined(_WIN32)
bool FindNodebridgeApi(NodebridgeApi* api) {
    using EnumFn = BOOL (WINAPI*)(HANDLE, HMODULE*, DWORD, LPDWORD);
    auto enum_modules = reinterpret_cast<EnumFn>(reinterpret_cast<void*>(
        GetProcAddress(GetModuleHandleW(L"kernel32.dll"), "K32EnumProcessModules")));
    if (!enum_modules) return false;
    std::vector<HMODULE> mods(512);
    DWORD needed = 0;
    for (;;) {
        DWORD bytes = static_cast<DWORD>(mods.size() * sizeof(HMODULE));
        if (!enum_modules(GetCurrentProcess(), mods.data(), bytes, &needed)) return false;
        if (needed <= bytes) break;
        mods.resize(needed / sizeof(HMODULE) + 16);
    }
    for (size_t i = 0; i < needed / sizeof(HMODULE); ++i) {
        FARPROC a = GetProcAddress(mods[i], NODEBRIDGE_OWNER_ACQUIRE_NAME);
        FARPROC r = GetProcAddress(mods[i], NODEBRIDGE_OWNER_RELEASE_NAME);
        if (a && r) {
            api->acquire = reinterpret_cast<nodebridge_owner_acquire_fn>(reinterpret_cast<void*>(a));
            api->release = reinterpret_cast<nodebridge_owner_release_fn>(reinterpret_cast<void*>(r));
            return true;
        }
    }
    return false;
}
#else
bool TryHandle(void* h, NodebridgeApi* api) {
    if (!h) return false;
    void* a = dlsym(h, NODEBRIDGE_OWNER_ACQUIRE_NAME);
    void* r = dlsym(h, NODEBRIDGE_OWNER_RELEASE_NAME);
    if (!a || !r) return false;
    api->acquire = reinterpret_cast<nodebridge_owner_acquire_fn>(a);
    api->release = reinterpret_cast<nodebridge_owner_release_fn>(r);
    return true;
}

// Python loads extension modules RTLD_LOCAL, so RTLD_DEFAULT does not see them: open every
// loaded object again (RTLD_NOLOAD) and look there.
bool TryPath(const char* path, NodebridgeApi* api) {
    if (!path || !*path) return false;
    void* h = dlopen(path, RTLD_LAZY | RTLD_NOLOAD);
    bool ok = TryHandle(h, api);
    if (h) dlclose(h);  // the extension module stays loaded by Python
    return ok;
}

#if defined(__APPLE__)
bool FindNodebridgeApi(NodebridgeApi* api) {
    if (TryHandle(RTLD_DEFAULT, api)) return true;
    for (uint32_t i = 0, n = _dyld_image_count(); i < n; ++i)
        if (TryPath(_dyld_get_image_name(i), api)) return true;
    return false;
}
#else
int PhdrCallback(struct dl_phdr_info* info, size_t, void* data) {
    return TryPath(info->dlpi_name, static_cast<NodebridgeApi*>(data)) ? 1 : 0;
}

bool FindNodebridgeApi(NodebridgeApi* api) {
    if (TryHandle(RTLD_DEFAULT, api)) return true;
    return dl_iterate_phdr(PhdrCallback, api) != 0;
}
#endif
#endif

// The value of globalThis[Symbol.for('nodebridge.owner')] (undefined if absent).
Napi::Value OwnerKeyValue(Napi::Env env) {
    Napi::Object global = env.Global();
    Napi::Value symbol_ctor = global.Get("Symbol");
    if (!symbol_ctor.IsFunction()) return env.Undefined();
    Napi::Value for_fn = symbol_ctor.As<Napi::Object>().Get("for");
    if (!for_fn.IsFunction()) return env.Undefined();
    Napi::Value key = for_fn.As<Napi::Function>().Call(
        symbol_ctor, { Napi::String::New(env, NODEBRIDGE_OWNER_SYMBOL) });
    if (key.IsEmpty() || !key.IsSymbol()) return env.Undefined();
    Napi::Value v = global.Get(key);
    return v.IsEmpty() ? env.Undefined() : v;
}

Napi::Value ThrowError(const Napi::Env& env, const std::string& msg) {
    Napi::Error::New(env, msg).ThrowAsJavaScriptException();
    return env.Null();
}

Napi::Value ThrowClosed(const Napi::Env& env) { return ThrowError(env, kClosedMessage); }

Napi::Value JsonParse(const Napi::Env& env, const std::string& text) {
    Napi::Object JSON = env.Global().Get("JSON").As<Napi::Object>();
    Napi::Function parse = JSON.Get("parse").As<Napi::Function>();
    return parse.Call(JSON, { Napi::String::New(env, text) });
}

py_handle_t HandleOf(const Napi::Object& obj) {
    Napi::Value v = obj.Get("_py_handle");
    return v.IsNumber() ? (py_handle_t) v.As<Napi::Number>().Int64Value() : 0;
}

Napi::Object MakeProxy(const Napi::Env& env, py_handle_t h);

// Python value -> JS (attached; borrows v): JSON-able values by value, the rest as a proxy.
Napi::Value ToJs(const Napi::Env& env, PyBridge* bridge, PyObject* v) {
    std::string basic;
    if (bridge->py_to_basic(v, basic)) return JsonParse(env, basic);
    return MakeProxy(env, bridge->register_object(v));
}

// JS call arguments -> new tuple (attached).
PyObject* BuildArgs(const Napi::CallbackInfo& info, PyBridge* bridge) {
    PyObject* args = PyTuple_New((Py_ssize_t) info.Length());
    if (!args) return nullptr;
    for (size_t i = 0; i < info.Length(); ++i) {
        Napi::Value a = info[i];
        PyObject* pa = nullptr;
        if (a.IsString()) pa = PyUnicode_FromString(a.As<Napi::String>().Utf8Value().c_str());
        else if (a.IsNumber()) pa = PyFloat_FromDouble(a.As<Napi::Number>().DoubleValue());
        else if (a.IsBoolean()) pa = PyBool_FromLong(a.As<Napi::Boolean>().Value() ? 1 : 0);
        else if (a.IsObject()) {
            // maybe it's a proxy => extract handle
            Napi::Object ao = a.As<Napi::Object>();
            if (ao.Has("_py_handle")) {
                PyObject* pyobj2 = bridge->get_object(HandleOf(ao));
                if (pyobj2) { Py_INCREF(pyobj2); pa = pyobj2; }
            }
        }
        if (!pa) {
            if (PyErr_Occurred()) { Py_DECREF(args); return nullptr; }
            pa = Py_None;
            Py_INCREF(Py_None);
        }
        PyTuple_SetItem(args, (Py_ssize_t) i, pa); // steals ref
    }
    return args;
}

// proxy.callAsync(...args): calls the Python object on a libuv threadpool thread (attached to
// the owning interpreter there) and settles the returned promise on the environment thread.
// Its Python references (PyWorkerRefs) are registered in the bridge's PyRefStore, so the
// owning interpreter's close hook can release them; they are only read or cleared attached,
// or under the store's mutex (ParkWorker / DropWorker).
class CallWorker : public Napi::AsyncWorker, private PyWorkerRefs {
public:
    // Attached. Takes over the references to fn and args.
    CallWorker(Napi::Env env, PyBridge* bridge, PyObject* fn, PyObject* args)
        : Napi::AsyncWorker(env, "pybridge.callAsync"),
          deferred_(Napi::Promise::Deferred::New(env)),
          bridge_(bridge), owner_(bridge->owner()) {
        this->fn = fn;
        this->args = args;
        bridge_->AddWorker(this);
    }

    ~CallWorker() override {
        PyAttach py(owner_);
        if (py.ok()) bridge_->DropWorker(this);
        else bridge_->ParkWorker(this);
    }

    Napi::Promise Promise() const { return deferred_.Promise(); }

protected:
    void Execute() override {
        PyAttach py(owner_);
        if (!py.ok()) { SetError(kClosedMessage); return; }  // refs: released by the hook
        // Attached and counted as in flight: the close hook cannot run meanwhile.
        PyObject* r = PyObject_CallObject(fn, args);
        Py_CLEAR(args);
        Py_CLEAR(fn);
        if (!r) { SetError("Python call failed: " + FetchPythonError()); return; }
        if (bridge_->py_to_basic(r, basic_)) {
            is_basic_ = true;
            Py_DECREF(r);
        } else {
            result = r;
        }
    }

    void OnOK() override {
        Napi::Env env = Env();
        Napi::HandleScope scope(env);
        Napi::Value v;
        if (is_basic_) {
            v = JsonParse(env, basic_);
        } else {
            PyAttach py(owner_);
            if (!py.ok()) {  // the result is released by the close hook / ~CallWorker
                deferred_.Reject(Napi::Error::New(env, kClosedMessage).Value());
                return;
            }
            v = MakeProxy(env, bridge_->register_object(result));
            Py_CLEAR(result);
        }
        if (env.IsExceptionPending()) deferred_.Reject(env.GetAndClearPendingException().Value());
        else deferred_.Resolve(v);
    }

    void OnError(const Napi::Error& e) override { deferred_.Reject(e.Value()); }

private:
    Napi::Promise::Deferred deferred_;
    PyBridge* bridge_;
    nodebridge_owner* owner_;
    std::string basic_;
    bool is_basic_ = false;
};

Napi::Value ProxyRelease(const Napi::CallbackInfo& info) {
    Napi::Env env = info.Env();
    Napi::Object th = info.This().As<Napi::Object>();
    py_handle_t hh = HandleOf(th);
    PyBridge* bridge = Bridge(env);
    if (hh != 0 && bridge) {
        PyAttach py(bridge->owner());
        if (!py.ok()) return ThrowClosed(env);
        bridge->release_object(hh);
        th.Set("_py_handle", Napi::Number::New(env, (double)0));
    }
    return env.Null();
}

Napi::Value ProxyGet(const Napi::CallbackInfo& info) {
    Napi::Env env = info.Env();
    Napi::Object th = info.This().As<Napi::Object>();
    if (info.Length() < 1 || !info[0].IsString()) {
        Napi::TypeError::New(env, "get expects attr name").ThrowAsJavaScriptException();
        return env.Null();
    }
    std::string attr = info[0].As<Napi::String>().Utf8Value();
    PyBridge* bridge = Bridge(env);
    PyAttach py(bridge->owner());
    if (!py.ok()) return ThrowClosed(env);
    PyObject* pobj = bridge->get_object(HandleOf(th));
    if (!pobj) return env.Null();
    PyObject* val = PyObject_GetAttrString(pobj, attr.c_str());
    if (!val) {
        PyErr_Clear();
        return env.Null();
    }
    Napi::Value out = ToJs(env, bridge, val);
    Py_DECREF(val);
    return out;
}

Napi::Value ProxySet(const Napi::CallbackInfo& info) {
    Napi::Env env = info.Env();
    Napi::Object th = info.This().As<Napi::Object>();
    if (info.Length() < 2 || !info[0].IsString()) {
        Napi::TypeError::New(env, "set expects (attr, value)").ThrowAsJavaScriptException();
        return env.Null();
    }
    std::string attr = info[0].As<Napi::String>().Utf8Value();
    Napi::Value val = info[1];
    if (!val.IsString() && !val.IsNumber() && !val.IsBoolean()) {
        // only support basic types in set for demo
        Napi::TypeError::New(env, "unsupported set value type in demo").ThrowAsJavaScriptException();
        return env.Null();
    }
    PyBridge* bridge = Bridge(env);
    PyAttach py(bridge->owner());
    if (!py.ok()) return ThrowClosed(env);
    PyObject* pobj = bridge->get_object(HandleOf(th));
    if (!pobj) return env.Null();
    PyObject* pyval = nullptr;
    if (val.IsString()) pyval = PyUnicode_FromString(val.As<Napi::String>().Utf8Value().c_str());
    else if (val.IsNumber()) pyval = PyFloat_FromDouble(val.As<Napi::Number>().DoubleValue());
    else pyval = PyBool_FromLong(val.As<Napi::Boolean>().Value() ? 1 : 0);
    int rc = pyval ? PyObject_SetAttrString(pobj, attr.c_str(), pyval) : -1;
    Py_XDECREF(pyval);
    if (rc != 0) return ThrowError(env, "PyObject_SetAttrString failed: " + FetchPythonError());
    return env.Null();
}

Napi::Value ProxyCall(const Napi::CallbackInfo& info) {
    Napi::Env env = info.Env();
    Napi::Object th = info.This().As<Napi::Object>();
    PyBridge* bridge = Bridge(env);
    PyAttach py(bridge->owner());
    if (!py.ok()) return ThrowClosed(env);
    PyObject* pobj = bridge->get_object(HandleOf(th));
    if (!pobj) return ThrowError(env, "object released");
    PyObject* args = BuildArgs(info, bridge);
    if (!args) return ThrowError(env, "Python call failed: " + FetchPythonError());
    PyObject* result = PyObject_CallObject(pobj, args);
    Py_DECREF(args);
    if (!result) return ThrowError(env, "Python call failed: " + FetchPythonError());
    Napi::Value out = ToJs(env, bridge, result);
    Py_DECREF(result);
    return out;
}

Napi::Value ProxyCallAsync(const Napi::CallbackInfo& info) {
    Napi::Env env = info.Env();
    Napi::Object th = info.This().As<Napi::Object>();
    PyBridge* bridge = Bridge(env);
    PyAttach py(bridge->owner());
    if (!py.ok()) return ThrowClosed(env);
    PyObject* pobj = bridge->get_object(HandleOf(th));
    if (!pobj) return ThrowError(env, "object released");
    PyObject* args = BuildArgs(info, bridge);
    if (!args) return ThrowError(env, "Python call failed: " + FetchPythonError());
    Py_INCREF(pobj);
    CallWorker* worker = new CallWorker(env, bridge, pobj, args);
    Napi::Promise promise = worker->Promise();
    worker->Queue();
    return promise;
}

// Proxy factory: create a JS object that can:
// - .call(...): call the Python object (if callable)
// - .callAsync(...): the same on a threadpool thread, returns a promise
// - .get(attr): get attribute
// - .set(attr, value): set attribute
// - .release(): free handle
Napi::Object MakeProxy(const Napi::Env& env, py_handle_t h) {
    Napi::Object obj = Napi::Object::New(env);
    obj.Set("_py_handle", Napi::Number::New(env, (double)h));
    obj.DefineProperties({
        Napi::PropertyDescriptor::Function(env, obj, "release", ProxyRelease),
        Napi::PropertyDescriptor::Function(env, obj, "get", ProxyGet),
        Napi::PropertyDescriptor::Function(env, obj, "set", ProxySet),
        Napi::PropertyDescriptor::Function(env, obj, "call", ProxyCall),
        Napi::PropertyDescriptor::Function(env, obj, "callAsync", ProxyCallAsync),
    });
    return obj;
}

Napi::Value RunPython(const Napi::CallbackInfo& info) {
    Napi::Env env = info.Env();
    if (info.Length() < 1 || !info[0].IsString()) {
        Napi::TypeError::New(env, "Expected python code string").ThrowAsJavaScriptException();
        return env.Null();
    }
    std::string code = info[0].As<Napi::String>().Utf8Value();
    PyBridge* bridge = Bridge(env);
    PyAttach py(bridge->owner());
    if (!py.ok()) return ThrowClosed(env);

    PyObject* locals = bridge->run_code_get_locals(code, "<string>");
    if (!locals) return ThrowError(env, "Python execution failed: " + FetchPythonError());
    PyObject* tops = bridge->get_top_level_objects(locals); // new ref
    Py_DECREF(locals);
    if (!tops) return ThrowError(env, "Failed to collect top-level objects");

    Napi::Object result = Napi::Object::New(env);
    PyObject *key, *value;
    Py_ssize_t pos = 0;
    while (PyDict_Next(tops, &pos, &key, &value)) {
        if (!PyUnicode_Check(key)) continue;
        const char* name = PyUnicode_AsUTF8AndSize(key, nullptr);
        if (!name) { PyErr_Clear(); continue; }
        Napi::Value v = ToJs(env, bridge, value);
        if (env.IsExceptionPending()) break;
        result.Set(name, v);
    }
    Py_DECREF(tops);
    return result;
}

}  // namespace

// Which Python serves this environment:
//  * nodebridge is not loaded in this process (plain node): pybridge embeds Python itself. A
//    Symbol.for('nodebridge.owner') value is ignored -- it is never dereferenced.
//  * nodebridge is loaded: the environment must carry a live owner record. The BigInt is only
//    a key for nodebridge_owner_acquire(); a forged/stale value, or none (e.g. a worker thread
//    of a nodebridge environment), makes require() throw. Falling back to PyGILState_Ensure
//    there would attach to the main interpreter regardless of which interpreter the
//    environment belongs to, with nothing tying its lifetime to that interpreter's -- exactly
//    the crash this protocol exists to prevent. A worker thread can adopt its parent's record
//    by defining the same symbol with the parent's value before requiring pybridge.
Napi::Object Init(Napi::Env env, Napi::Object exports) {
    PyBridge* bridge = Bridge(env);
    if (!bridge) {
        nodebridge_owner* owner = nullptr;
        NodebridgeApi api;
        if (FindNodebridgeApi(&api)) {
            Napi::Value key = OwnerKeyValue(env);
            bool lossless = false;
            uint64_t addr = key.IsBigInt() ? key.As<Napi::BigInt>().Uint64Value(&lossless) : 0;
            if (env.IsExceptionPending()) return exports;
            if (!key.IsBigInt()) {
                Napi::Error::New(env, "pybridge: this Node.js environment was not created by "
                                      "nodebridge (no owner record, e.g. a worker thread); "
                                      "Python is not available here").ThrowAsJavaScriptException();
                return exports;
            }
            owner = lossless ? api.acquire(addr) : nullptr;
            if (owner && (owner->magic != NODEBRIDGE_OWNER_MAGIC ||
                          owner->version < NODEBRIDGE_OWNER_VERSION)) {
                api.release(owner);
                owner = nullptr;
            }
            if (!owner) {
                Napi::Error::New(env, "pybridge: Symbol.for('nodebridge.owner') is not a live "
                                      "nodebridge owner record").ThrowAsJavaScriptException();
                return exports;
            }
        }
        bridge = new PyBridge(owner, owner ? api.release : nullptr);
        env.SetInstanceData<PyBridge>(bridge);  // deleted when the environment is torn down
    }
    exports.Set("runPython", Napi::Function::New(env, RunPython));
    // true when the environment was created by nodebridge (callbacks go to its interpreter)
    exports.Set("ownedByNodebridge", Napi::Boolean::New(env, bridge->owner() != nullptr));
    return exports;
}

NODE_API_MODULE(pybridge, Init)
