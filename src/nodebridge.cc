#include <Python.h>
#include "nodewrapper.h"
#include <iostream>

#ifdef __cplusplus
extern "C" {
#endif

static NodeBridge *g_bridge = nullptr;

struct PyNodeObject {
    PyObject_HEAD
    node_handle_t handle;
};

static void PyNode_dealloc(PyNodeObject* self) {
    if (g_bridge && self->handle != 0)
        g_bridge->ReleaseObject(self->handle);
    Py_TYPE(self)->tp_free((PyObject*)self);
}

static PyObject* PyNode_release(PyNodeObject* self, PyObject* args) {
    if (g_bridge && self->handle != 0) {
        g_bridge->ReleaseObject(self->handle);
        self->handle = 0;
    }
    Py_RETURN_NONE;
}

static PyObject* PyNode_get(PyNodeObject* self, PyObject* args) {
    const char* name;
    if (!PyArg_ParseTuple(args, "s", &name))
        return nullptr;
    v8::Local<v8::Value> obj = g_bridge->GetObject(self->handle);
    if (obj.IsEmpty()) Py_RETURN_NONE;

    v8::Isolate* iso = g_bridge->GetIsolate();
    v8::HandleScope scope(iso);
    v8::Local<v8::Context> ctx = iso->GetCurrentContext();

    v8::Local<v8::Object> jsobj = obj->ToObject(ctx).ToLocalChecked();
    v8::Local<v8::Value> val;
    if (!jsobj->Get(ctx, v8::String::NewFromUtf8(iso, name).ToLocalChecked()).ToLocal(&val))
        Py_RETURN_NONE;

    std::string s;
    double d;
    if (g_bridge->ValueToString(val, s))
        return PyUnicode_FromString(s.c_str());
    if (g_bridge->ValueToNumber(val, d))
        return PyFloat_FromDouble(d);

    node_handle_t nh = g_bridge->RegisterObject(val);
    PyNodeObject* wrapped = PyObject_New(PyNodeObject, Py_TYPE(self));
    wrapped->handle = nh;
    return (PyObject*)wrapped;
}

static PyObject* PyNode_set(PyNodeObject* self, PyObject* args) {
    const char* name;
    PyObject* value;
    if (!PyArg_ParseTuple(args, "sO", &name, &value))
        return nullptr;

    v8::Isolate* iso = g_bridge->GetIsolate();
    v8::HandleScope scope(iso);
    v8::Local<v8::Context> ctx = iso->GetCurrentContext();
    v8::Local<v8::Value> val;

    if (PyUnicode_Check(value)) {
        val = v8::String::NewFromUtf8(iso, PyUnicode_AsUTF8(value)).ToLocalChecked();
    } else if (PyFloat_Check(value) || PyLong_Check(value)) {
        val = v8::Number::New(iso, PyFloat_AsDouble(value));
    } else if (PyBool_Check(value)) {
        val = v8::Boolean::New(iso, value == Py_True);
    } else {
        PyErr_SetString(PyExc_TypeError, "Unsupported set value type");
        return nullptr;
    }

    v8::Local<v8::Value> obj = g_bridge->GetObject(self->handle);
    if (obj.IsEmpty()) Py_RETURN_NONE;
    v8::Local<v8::Object> jsobj = obj->ToObject(ctx).ToLocalChecked();
    jsobj->Set(ctx, v8::String::NewFromUtf8(iso, name).ToLocalChecked(), val).Check();
    Py_RETURN_NONE;
}

static PyObject* PyNode_call(PyNodeObject* self, PyObject* args) {
    v8::Isolate* iso = g_bridge->GetIsolate();
    v8::HandleScope scope(iso);
    v8::Local<v8::Context> ctx = iso->GetCurrentContext();
    v8::Local<v8::Value> funcVal = g_bridge->GetObject(self->handle);
    if (funcVal.IsEmpty() || !funcVal->IsFunction()) {
        PyErr_SetString(PyExc_TypeError, "Object not callable");
        return nullptr;
    }

    v8::Local<v8::Function> func = funcVal.As<v8::Function>();
    std::vector<v8::Local<v8::Value>> argv;
    Py_ssize_t argc = PyTuple_Size(args);
    argv.reserve(argc);

    for (Py_ssize_t i = 0; i < argc; ++i) {
        PyObject* a = PyTuple_GetItem(args, i);
        if (PyUnicode_Check(a))
            argv.push_back(v8::String::NewFromUtf8(iso, PyUnicode_AsUTF8(a)).ToLocalChecked());
        else if (PyFloat_Check(a) || PyLong_Check(a))
            argv.push_back(v8::Number::New(iso, PyFloat_AsDouble(a)));
        else if (PyBool_Check(a))
            argv.push_back(v8::Boolean::New(iso, a == Py_True));
        else if (PyObject_TypeCheck(a, Py_TYPE(self))) {
            node_handle_t h2 = ((PyNodeObject*)a)->handle;
            argv.push_back(g_bridge->GetObject(h2));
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

    std::string s;
    double d;
    if (g_bridge->ValueToString(result, s))
        return PyUnicode_FromString(s.c_str());
    if (g_bridge->ValueToNumber(result, d))
        return PyFloat_FromDouble(d);

    node_handle_t nh = g_bridge->RegisterObject(result);
    PyNodeObject* wrapped = PyObject_New(PyNodeObject, Py_TYPE(self));
    wrapped->handle = nh;
    return (PyObject*)wrapped;
}

static PyMethodDef PyNode_methods[] = {
    {"get", (PyCFunction)PyNode_get, METH_VARARGS, "Get JS property"},
    {"set", (PyCFunction)PyNode_set, METH_VARARGS, "Set JS property"},
    {"call", (PyCFunction)PyNode_call, METH_VARARGS, "Call JS function"},
    {"release", (PyCFunction)PyNode_release, METH_NOARGS, "Release handle"},
    {nullptr, nullptr, 0, nullptr}
};

static PyTypeObject PyNode_Type = {
    PyVarObject_HEAD_INIT(nullptr, 0)
    "nodebridge.NodeObject", sizeof(PyNodeObject)
};

static PyObject* run_js(PyObject* self, PyObject* args) {
    const char* code;
    if (!PyArg_ParseTuple(args, "s", &code))
        return nullptr;

    v8::Local<v8::Value> result = g_bridge->RunScript(code);
    if (result.IsEmpty()) {
        PyErr_SetString(PyExc_RuntimeError, "JS execution failed");
        return nullptr;
    }

    std::string s;
    double d;
    if (g_bridge->ValueToString(result, s))
        return PyUnicode_FromString(s.c_str());
    if (g_bridge->ValueToNumber(result, d))
        return PyFloat_FromDouble(d);

    node_handle_t h = g_bridge->RegisterObject(result);
    PyNodeObject* wrapped = PyObject_New(PyNodeObject, &PyNode_Type);
    wrapped->handle = h;
    return (PyObject*)wrapped;
}

static PyMethodDef NodeBridgeMethods[] = {
    {"run_js", (PyCFunction)run_js, METH_VARARGS, "Run JavaScript code"},
    {nullptr, nullptr, 0, nullptr}
};

static struct PyModuleDef nodebridge_module = {
    PyModuleDef_HEAD_INIT, "nodebridge",
    "Bridge between Python and Node (V8)", -1, NodeBridgeMethods
};

PyMODINIT_FUNC PyInit_nodebridge(void) {
    if (!g_bridge)
        g_bridge = new NodeBridge();

    PyNode_Type.tp_flags = Py_TPFLAGS_DEFAULT;
    PyNode_Type.tp_methods = PyNode_methods;
    PyNode_Type.tp_dealloc = (destructor)PyNode_dealloc;
    if (PyType_Ready(&PyNode_Type) < 0)
        return nullptr;

    PyObject* m = PyModule_Create(&nodebridge_module);
    if (!m)
        return nullptr;

    Py_INCREF(&PyNode_Type);
    PyModule_AddObject(m, "NodeObject", (PyObject*)&PyNode_Type);
    return m;
}

#ifdef __cplusplus
}
#endif
