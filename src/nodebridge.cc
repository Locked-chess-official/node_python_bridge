// nodebridge.cc
#include "nodewrapper.h"
#include <Python.h>
#include <memory>
#include <vector>
#include <string>
#include <iostream>

// Forward-get bridge (lazy init)
static NodeBridge* get_bridge() {
    static NodeBridge* bridge = nullptr;
    if (!bridge) {
        bridge = new NodeBridge();
        if (!bridge->InitializeIfNeeded()) {
            PyErr_SetString(PyExc_RuntimeError, "Failed to initialize NodeBridge");
            return nullptr;
        }
    }
    return bridge;
}

// ---------------- PyNodeObject type ----------------
typedef struct {
    PyObject_HEAD
    // Per-PyNodeObject V8 references (heap-allocated globals)
    v8::Isolate* isolate;
    v8::Global<v8::Context>* context; // pointer to heap-allocated Global
    v8::Global<v8::Value>* value;     // pointer to heap-allocated Global
    bool owns_ref;
} PyNodeObject;

// Forward decl of PyNode_Type
static PyTypeObject PyNode_Type;

// Utility: create a new PyNodeObject that wraps a V8 value
static PyObject* WrapV8Value(NodeBridge* bridge, v8::Local<v8::Value> val) {
    if (!bridge) {
        PyErr_SetString(PyExc_RuntimeError, "No NodeBridge available");
        return nullptr;
    }
    v8::Isolate* iso = bridge->GetIsolate();
    if (!iso) {
        PyErr_SetString(PyExc_RuntimeError, "No V8 isolate");
        return nullptr;
    }

    // primitives -> Python types
    std::string s;
    double d;
    // Note: Use IsString/IsNumber/IsBoolean first to avoid converting objects to string.
    if (val->IsString()) {
        if (bridge->ValueToString(val, s))
            return PyUnicode_FromString(s.c_str());
    } else if (val->IsNumber()) {
        if (bridge->ValueToNumber(val, d))
            return PyFloat_FromDouble(d);
    } else if (val->IsBoolean()) {
        return PyBool_FromLong(val->BooleanValue(iso));
    } else if (val->IsNull() || val->IsUndefined()) {
        Py_INCREF(Py_None);
        return Py_None;
    }

    // complex types -> NodeObject wrapper
    PyNodeObject* pyobj = (PyNodeObject*)PyObject_New(PyNodeObject, &PyNode_Type);
    if (!pyobj) {
        PyErr_NoMemory();
        return nullptr;
    }

    pyobj->isolate = iso;
    // allocate new v8::Global copies on heap (so we can manage lifetime easily)
    pyobj->context = new v8::Global<v8::Context>(iso, bridge->GetContext());
    pyobj->value = new v8::Global<v8::Value>(iso, val);
    pyobj->owns_ref = true;
    return (PyObject*)pyobj;
}

// Dealloc
static void PyNode_dealloc(PyNodeObject* self) {
    if (self->owns_ref) {
        if (self->value) {
            self->value->Reset();
            delete self->value;
            self->value = nullptr;
        }
        if (self->context) {
            self->context->Reset();
            delete self->context;
            self->context = nullptr;
        }
    }
    Py_TYPE(self)->tp_free((PyObject*)self);
}

// Helper: get v8::Local<v8::Value> from PyNodeObject (safely)
static v8::Local<v8::Value> PyNode_GetLocalValue(PyNodeObject* self) {
    if (!self || !self->value || !self->isolate) return v8::Local<v8::Value>();
    return self->value->Get(self->isolate);
}

// ---------------- NodeObject methods ----------------

// get(name)
static PyObject* PyNode_get(PyNodeObject* self, PyObject* args) {
    const char* name;
    if (!PyArg_ParseTuple(args, "s", &name)) return nullptr;

    NodeBridge* bridge = get_bridge();
    if (!bridge) {
        PyErr_SetString(PyExc_RuntimeError, "Failed to get NodeBridge");
        return nullptr;
    }

    if (!self->isolate || !self->value || !self->context) {
        PyErr_SetString(PyExc_RuntimeError, "Invalid NodeObject");
        return nullptr;
    }

    v8::Isolate* iso = self->isolate;
    v8::Isolate::Scope isolate_scope(iso);
    v8::HandleScope handle_scope(iso);
    v8::Local<v8::Context> ctx = self->context->Get(iso);
    v8::Context::Scope context_scope(ctx);

    v8::Local<v8::Value> objVal = self->value->Get(iso);
    if (objVal.IsEmpty() || !objVal->IsObject()) {
        Py_RETURN_NONE;
    }

    v8::Local<v8::Object> jsobj = objVal.As<v8::Object>();
    v8::Local<v8::String> key = v8::String::NewFromUtf8(iso, name).ToLocalChecked();
    v8::Local<v8::Value> prop;
    if (!jsobj->Get(ctx, key).ToLocal(&prop)) {
        Py_RETURN_NONE;
    }

    return WrapV8Value(bridge, prop);
}

// set(name, value)
static PyObject* PyNode_set(PyNodeObject* self, PyObject* args) {
    const char* name;
    PyObject* value;
    if (!PyArg_ParseTuple(args, "sO", &name, &value)) return nullptr;

    NodeBridge* bridge = get_bridge();
    if (!bridge) {
        PyErr_SetString(PyExc_RuntimeError, "Failed to get NodeBridge");
        return nullptr;
    }

    if (!self->isolate || !self->value || !self->context) {
        PyErr_SetString(PyExc_RuntimeError, "Invalid NodeObject");
        return nullptr;
    }

    v8::Isolate* iso = self->isolate;
    v8::Isolate::Scope isolate_scope(iso);
    v8::HandleScope handle_scope(iso);
    v8::Local<v8::Context> ctx = self->context->Get(iso);
    v8::Context::Scope context_scope(ctx);

    v8::Local<v8::Value> objVal = self->value->Get(iso);
    if (objVal.IsEmpty() || !objVal->IsObject()) {
        PyErr_SetString(PyExc_TypeError, "Target is not an object");
        return nullptr;
    }
    v8::Local<v8::Object> jsobj = objVal.As<v8::Object>();

    v8::Local<v8::Value> v;
    if (PyUnicode_Check(value)) {
        v = v8::String::NewFromUtf8(iso, PyUnicode_AsUTF8(value)).ToLocalChecked();
    } else if (PyLong_Check(value) || PyFloat_Check(value)) {
        v = v8::Number::New(iso, PyFloat_AsDouble(value));
    } else if (PyBool_Check(value)) {
        v = v8::Boolean::New(iso, value == Py_True);
    } else if (PyObject_TypeCheck(value, &PyNode_Type)) {
        PyNodeObject* other = (PyNodeObject*)value;
        if (!other->isolate || !other->value) {
            v = v8::Undefined(iso);
        } else {
            // If other is from different isolate/context this might be unsafe.
            if (other->isolate != iso) {
                PyErr_SetString(PyExc_TypeError, "Cannot use NodeObject from different isolate");
                return nullptr;
            }
            v = other->value->Get(iso);
        }
    } else if (value == Py_None) {
        v = v8::Null(iso);
    } else {
        // unsupported type -> undefined
        v = v8::Undefined(iso);
    }

    v8::Local<v8::String> key = v8::String::NewFromUtf8(iso, name).ToLocalChecked();
    v8::Maybe<bool> set_ok = jsobj->Set(ctx, key, v);
    if (set_ok.IsNothing() || !set_ok.FromJust()) {
        PyErr_SetString(PyExc_RuntimeError, "Failed to set property on JS object");
        return nullptr;
    }

    Py_RETURN_NONE;
}

// call(*args)
static PyObject* PyNode_call(PyNodeObject* self, PyObject* args) {
    NodeBridge* bridge = get_bridge();
    if (!bridge) {
        PyErr_SetString(PyExc_RuntimeError, "Failed to get NodeBridge");
        return nullptr;
    }
    if (!self->isolate || !self->value || !self->context) {
        PyErr_SetString(PyExc_RuntimeError, "Invalid NodeObject");
        return nullptr;
    }

    v8::Isolate* iso = self->isolate;
    v8::Isolate::Scope isolate_scope(iso);
    v8::HandleScope handle_scope(iso);
    v8::Local<v8::Context> ctx = self->context->Get(iso);
    v8::Context::Scope context_scope(ctx);

    v8::Local<v8::Value> funcVal = self->value->Get(iso);
    if (funcVal.IsEmpty() || !funcVal->IsFunction()) {
        PyErr_SetString(PyExc_TypeError, "Object not callable");
        return nullptr;
    }

    v8::Local<v8::Function> func = funcVal.As<v8::Function>();

    Py_ssize_t argc = PyTuple_Size(args);
    std::vector<v8::Local<v8::Value>> argv;
    argv.reserve(argc);

    for (Py_ssize_t i = 0; i < argc; ++i) {
        PyObject* a = PyTuple_GetItem(args, i);
        if (PyUnicode_Check(a)) {
            argv.push_back(v8::String::NewFromUtf8(iso, PyUnicode_AsUTF8(a)).ToLocalChecked());
        } else if (PyLong_Check(a) || PyFloat_Check(a)) {
            argv.push_back(v8::Number::New(iso, PyFloat_AsDouble(a)));
        } else if (PyBool_Check(a)) {
            argv.push_back(v8::Boolean::New(iso, a == Py_True));
        } else if (PyObject_TypeCheck(a, &PyNode_Type)) {
            PyNodeObject* other = (PyNodeObject*)a;
            if (!other->isolate || !other->value) {
                argv.push_back(v8::Undefined(iso));
            } else {
                if (other->isolate != iso) {
                    PyErr_SetString(PyExc_TypeError, "Cannot pass NodeObject from different isolate");
                    return nullptr;
                }
                argv.push_back(other->value->Get(iso));
            }
        } else {
            argv.push_back(v8::Undefined(iso));
        }
    }

    v8::TryCatch trycatch(iso);
    v8::Local<v8::Value> result;
    if (!func->Call(ctx, ctx->Global(), (int)argv.size(), argv.data()).ToLocal(&result)) {
        v8::String::Utf8Value err(iso, trycatch.Exception());
        PyErr_Format(PyExc_RuntimeError, "JS Error: %s", *err ? *err : "unknown");
        return nullptr;
    }

    return WrapV8Value(bridge, result);
}

// release()
static PyObject* PyNode_release(PyNodeObject* self, PyObject* args) {
    if (self->value && self->owns_ref) {
        if (self->value) {
            self->value->Reset();
            delete self->value;
            self->value = nullptr;
        }
        if (self->context) {
            self->context->Reset();
            delete self->context;
            self->context = nullptr;
        }
        self->owns_ref = false;
    }
    Py_RETURN_NONE;
}

// Methods table
static PyMethodDef PyNode_methods[] = {
    {"get", (PyCFunction)PyNode_get, METH_VARARGS, "Get JS property"},
    {"set", (PyCFunction)PyNode_set, METH_VARARGS, "Set JS property"},
    {"call", (PyCFunction)PyNode_call, METH_VARARGS, "Call JS function"},
    {"release", (PyCFunction)PyNode_release, METH_NOARGS, "Release underlying V8 reference"},
    {nullptr, nullptr, 0, nullptr}
};

// Initialize PyNode_Type
static void EnsurePyNodeTypeReady() {
    if (PyNode_Type.tp_name && PyNode_Type.tp_name[0]) return; // simple guard
    memset(&PyNode_Type, 0, sizeof(PyNode_Type));
    PyNode_Type.tp_name = "nodebridge.NodeObject";
    PyNode_Type.tp_basicsize = sizeof(PyNodeObject);
    PyNode_Type.tp_flags = Py_TPFLAGS_DEFAULT;
    PyNode_Type.tp_doc = "NodeObject wrapping a V8 value";
    PyNode_Type.tp_dealloc = (destructor)PyNode_dealloc;
    PyNode_Type.tp_methods = PyNode_methods;
}

// ---------------- run_js and module wiring ----------------

// run_js: execute script and return dict of global properties
static PyObject* run_js(PyObject* self, PyObject* args) {
    const char* code;
    if (!PyArg_ParseTuple(args, "s", &code)) {
        PyErr_SetString(PyExc_TypeError, "Expected a string argument");
        return nullptr;
    }

    NodeBridge* bridge = get_bridge();
    if (!bridge) {
        PyErr_SetString(PyExc_RuntimeError, "Failed to get NodeBridge");
        return nullptr;
    }

    v8::Isolate* iso = bridge->GetIsolate();
    if (!iso) {
        PyErr_SetString(PyExc_RuntimeError, "Invalid V8 isolate");
        return nullptr;
    }

    v8::Isolate::Scope isolate_scope(iso);
    v8::HandleScope handle_scope(iso);
    v8::Local<v8::Context> ctx = bridge->GetContext();
    if (ctx.IsEmpty()) {
        PyErr_SetString(PyExc_RuntimeError, "Invalid V8 context");
        return nullptr;
    }
    v8::Context::Scope context_scope(ctx);

    v8::TryCatch trycatch(iso);
    v8::Local<v8::Value> result = bridge->RunScript(code);
    if (result.IsEmpty()) {
        v8::String::Utf8Value err(iso, trycatch.Exception());
        PyErr_Format(PyExc_RuntimeError, "JS execution failed: %s", *err ? *err : "unknown");
        return nullptr;
    }

    v8::Local<v8::Object> global = ctx->Global();
    v8::Local<v8::Array> props;
    if (!global->GetOwnPropertyNames(ctx).ToLocal(&props)) {
        PyErr_SetString(PyExc_RuntimeError, "Failed to enumerate global properties");
        return nullptr;
    }

    EnsurePyNodeTypeReady();
    if (PyType_Ready(&PyNode_Type) < 0) return nullptr;

    PyObject* py_dict = PyDict_New();
    uint32_t len = props->Length();
    for (uint32_t i = 0; i < len; ++i) {
        v8::Local<v8::Value> key_val;
        if (!props->Get(ctx, i).ToLocal(&key_val)) continue;
        v8::String::Utf8Value key_utf8(iso, key_val);
        if (!*key_utf8) continue;
        std::string key(*key_utf8);

        v8::Local<v8::Value> val;
        if (!global->Get(ctx, key_val).ToLocal(&val)) continue;

        PyObject* py_val = WrapV8Value(bridge, val);
        if (!py_val) {
            // skip on error (WrapV8Value sets Python error)
            PyErr_Clear();
            continue;
        }
        PyDict_SetItemString(py_dict, key.c_str(), py_val);
        Py_XDECREF(py_val); // dict holds reference
    }

    return py_dict;
}

// Module methods
static PyMethodDef NodeBridgeMethods[] = {
    {"run_js", (PyCFunction)run_js, METH_VARARGS, "Run JavaScript code and return global namespace dict"},
    {nullptr, nullptr, 0, nullptr}
};

// Module definition
static struct PyModuleDef nodebridge_module = {
    PyModuleDef_HEAD_INIT,
    "nodebridge",
    "Bridge between Python and Node (V8) — wrapper with per-object V8 globals",
    -1,
    NodeBridgeMethods
};

// Module init
PyMODINIT_FUNC PyInit_nodebridge(void) {
    EnsurePyNodeTypeReady();
    if (PyType_Ready(&PyNode_Type) < 0) return nullptr;

    PyObject* m = PyModule_Create(&nodebridge_module);
    if (!m) return nullptr;

    Py_INCREF(&PyNode_Type);
    PyModule_AddObject(m, "NodeObject", (PyObject*)&PyNode_Type);
    return m;
}
