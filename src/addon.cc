#include <napi.h>
#include "pywrapper.h"
#include <iostream>

static PyBridge *g_bridge = nullptr;

// helper: wrap a Python object handle into a JS object (proxy-like)
Napi::Object makeProxyForPyObject(const Napi::Env& env, PyBridge* bridge, py_handle_t h);

Napi::Value runPython(const Napi::CallbackInfo& info) {
    Napi::Env env = info.Env();
    if (info.Length() < 1 || !info[0].IsString()) {
        Napi::TypeError::New(env, "Expected python code string").ThrowAsJavaScriptException();
        return env.Null();
    }
    std::string code = info[0].As<Napi::String>().Utf8Value();

    PyObject* locals = g_bridge->run_code_get_locals(code, "<string>");
    if (!locals) {
        Napi::Error::New(env, "Python execution failed (see stderr)").ThrowAsJavaScriptException();
        return env.Null();
    }

    PyObject* tops = g_bridge->get_top_level_objects(locals); // new ref
    Py_DECREF(locals);
    if (!tops) {
        Napi::Error::New(env, "Failed to collect top-level objects").ThrowAsJavaScriptException();
        return env.Null();
    }

    Napi::Object result = Napi::Object::New(env);

    PyObject* key, *value;
    Py_ssize_t pos = 0;

    while (PyDict_Next(tops, &pos, &key, &value)) {
        if (!PyUnicode_Check(key)) continue;
        const char* name = PyUnicode_AsUTF8(key);
        // try to convert basic types to native JS if possible
        std::string basic;
        if (g_bridge->py_to_basic(value, basic)) {
            // parse small JSON string to JS value (cheap trick)
            // build: JSON.parse(basic)
            Napi::String jsSrc = Napi::String::New(env, basic);
            Napi::Object global = env.Global();
            Napi::Object JSON = global.Get("JSON").As<Napi::Object>();
            Napi::Function parse = JSON.Get("parse").As<Napi::Function>();
            Napi::Value parsed = parse.Call(JSON, { jsSrc });
            result.Set(name, parsed);
        } else {
            // non-basic -> register and create proxy
            py_handle_t h = g_bridge->register_object(value);
            Napi::Object proxy = makeProxyForPyObject(env, g_bridge, h);
            result.Set(name, proxy);
        }
    }

    Py_DECREF(tops);
    return result;
}

// Proxy factory: create a JS object that can:
// - .call(...): call the Python object (if callable)
// - .get(attr): get attribute
// - .set(attr, value): set attribute
// - .release(): free handle
Napi::Object makeProxyForPyObject(const Napi::Env& env, PyBridge* bridge, py_handle_t h) {
    Napi::Object obj = Napi::Object::New(env);
    obj.Set("_py_handle", Napi::Number::New(env, (double)h));

    obj.DefineProperties({
        Napi::PropertyDescriptor::Function(env, obj, "release", [](const Napi::CallbackInfo& info)->Napi::Value{
            Napi::Env env = info.Env();
            Napi::Object th = info.This().As<Napi::Object>();
            py_handle_t hh = (py_handle_t) th.Get("_py_handle").As<Napi::Number>().Int64Value();
            if (hh != 0 && g_bridge) {
                g_bridge->release_object(hh);
                th.Set("_py_handle", Napi::Number::New(env, (double)0));
            }
            return env.Null();
        }),
        Napi::PropertyDescriptor::Function(env, obj, "get", [](const Napi::CallbackInfo& info)->Napi::Value{
            Napi::Env env = info.Env();
            Napi::Object th = info.This().As<Napi::Object>();
            if (info.Length()<1) { Napi::TypeError::New(env,"get expects attr name").ThrowAsJavaScriptException(); return env.Null(); }
            std::string attr = info[0].As<Napi::String>().Utf8Value();
            py_handle_t hh = (py_handle_t) th.Get("_py_handle").As<Napi::Number>().Int64Value();
            PyObject* pobj = g_bridge->get_object(hh);
            if (!pobj) return env.Null();

            PyGILState_STATE gstate = PyGILState_Ensure();
            PyObject* val = PyObject_GetAttrString(pobj, attr.c_str());
            if (!val) {
                PyErr_Clear();
                PyGILState_Release(gstate);
                return env.Null();
            }
            std::string basic;
            Napi::Value out;
            if (g_bridge->py_to_basic(val, basic)) {
                Napi::Object global = env.Global();
                Napi::Object JSON = global.Get("JSON").As<Napi::Object>();
                Napi::Function parse = JSON.Get("parse").As<Napi::Function>();
                out = parse.Call(JSON, { Napi::String::New(env, basic) });
                Py_DECREF(val);
                PyGILState_Release(gstate);
                return out;
            } else {
                // register and return proxy
                py_handle_t newh = g_bridge->register_object(val);
                Py_DECREF(val);
                PyGILState_Release(gstate);
                return makeProxyForPyObject(env, g_bridge, newh);
            }
        }),
        Napi::PropertyDescriptor::Function(env, obj, "set", [](const Napi::CallbackInfo& info)->Napi::Value{
            Napi::Env env = info.Env();
            Napi::Object th = info.This().As<Napi::Object>();
            if (info.Length()<2) { Napi::TypeError::New(env,"set expects (attr, value)").ThrowAsJavaScriptException(); return env.Null(); }
            std::string attr = info[0].As<Napi::String>().Utf8Value();
            Napi::Value val = info[1];
            py_handle_t hh = (py_handle_t) th.Get("_py_handle").As<Napi::Number>().Int64Value();
            PyObject* pobj = g_bridge->get_object(hh);
            if (!pobj) return env.Null();

            PyGILState_STATE gstate = PyGILState_Ensure();
            // only support basic types in set for demo
            PyObject* pyval = nullptr;
            if (val.IsString()) {
                std::string s = val.As<Napi::String>().Utf8Value();
                pyval = PyUnicode_FromString(s.c_str());
            } else if (val.IsNumber()) {
                double d = val.As<Napi::Number>().DoubleValue();
                pyval = PyFloat_FromDouble(d);
            } else if (val.IsBoolean()) {
                pyval = PyBool_FromLong(val.As<Napi::Boolean>().Value() ? 1 : 0);
            } else {
                // not supported
                PyGILState_Release(gstate);
                Napi::TypeError::New(env, "unsupported set value type in demo").ThrowAsJavaScriptException();
                return env.Null();
            }
            int rc = PyObject_SetAttrString(pobj, attr.c_str(), pyval);
            Py_DECREF(pyval);
            PyGILState_Release(gstate);
            if (rc != 0) {
                Napi::Error::New(env, "PyObject_SetAttrString failed").ThrowAsJavaScriptException();
            }
            return env.Null();
        }),
        Napi::PropertyDescriptor::Function(env, obj, "call", [](const Napi::CallbackInfo& info)->Napi::Value{
            Napi::Env env = info.Env();
            Napi::Object th = info.This().As<Napi::Object>();
            py_handle_t hh = (py_handle_t) th.Get("_py_handle").As<Napi::Number>().Int64Value();
            PyObject* pobj = g_bridge->get_object(hh);
            if (!pobj) {
                Napi::Error::New(env, "object released").ThrowAsJavaScriptException();
                return env.Null();
            }
            // build args
            PyGILState_STATE gstate = PyGILState_Ensure();
            PyObject* args = PyTuple_New(info.Length());
            for (size_t i=0;i<info.Length();++i) {
                Napi::Value a = info[i];
                PyObject* pa = nullptr;
                if (a.IsString()) pa = PyUnicode_FromString(a.As<Napi::String>().Utf8Value().c_str());
                else if (a.IsNumber()) pa = PyFloat_FromDouble(a.As<Napi::Number>().DoubleValue());
                else if (a.IsBoolean()) pa = PyBool_FromLong(a.As<Napi::Boolean>().Value()?1:0);
                else if (a.IsObject()) {
                    // maybe it's a proxy => extract handle
                    Napi::Object ao = a.As<Napi::Object>();
                    if (ao.Has("_py_handle")) {
                        py_handle_t hh2 = (py_handle_t) ao.Get("_py_handle").As<Napi::Number>().Int64Value();
                        PyObject* pyobj2 = g_bridge->get_object(hh2);
                        if (pyobj2) { Py_INCREF(pyobj2); pa = pyobj2; }
                    }
                }
                if (!pa) pa = Py_None, Py_INCREF(Py_None);
                PyTuple_SetItem(args, (Py_ssize_t)i, pa); // steals ref
            }

            PyObject* result = PyObject_CallObject(pobj, args);
            Py_DECREF(args);
            if (!result) {
                PyErr_Print();
                PyGILState_Release(gstate);
                Napi::Error::New(env, "Python call failed (see stderr)").ThrowAsJavaScriptException();
                return env.Null();
            }

            std::string basic;
            Napi::Value out;
            if (g_bridge->py_to_basic(result, basic)) {
                Napi::Object global = env.Global();
                Napi::Object JSON = global.Get("JSON").As<Napi::Object>();
                Napi::Function parse = JSON.Get("parse").As<Napi::Function>();
                out = parse.Call(JSON, { Napi::String::New(env, basic) });
                Py_DECREF(result);
                PyGILState_Release(gstate);
                return out;
            } else {
                py_handle_t newh = g_bridge->register_object(result);
                Py_DECREF(result);
                PyGILState_Release(gstate);
                return makeProxyForPyObject(env, g_bridge, newh);
            }
        })
    });

    return obj;
}

static void cleanup_bridge(void* arg) {
    delete g_bridge;
    g_bridge = nullptr;
}

Napi::Object Init(Napi::Env env, Napi::Object exports) {
    g_bridge = new PyBridge();

    exports.Set("runPython", Napi::Function::New(env, runPython));

    // optional: cleanup on unload
    napi_add_env_cleanup_hook(env, cleanup_bridge, nullptr);

    return exports;
}

NODE_API_MODULE(pybridge, Init)
