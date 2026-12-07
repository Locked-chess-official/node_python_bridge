// nodebridge.cc -- Python extension module: run Node.js from Python.
//
//   import nodebridge
//   a = nodebridge.NodeInterpreter()          # own isolate/context/event loop
//   a.run("var x = 1")                         # same namespace for every run()
//   a.run("import fs from 'node:fs'; x + 1")  # static import / top-level await
//   b = nodebridge.NodeInterpreter()          # fully isolated from `a`
#define PY_SSIZE_T_CLEAN
// Built against the Python Limited API (stable ABI, abi3): one binary for every
// CPython >= 3.10. setup.py passes the same value; keep them in sync.
#ifndef Py_LIMITED_API
#define Py_LIMITED_API 0x030A0000
#endif
#include <Python.h>
#include <cstddef>

// pyconfig.h (Windows) defines COMPILER, which collides with v8::StateTag::COMPILER.
#ifdef COMPILER
#undef COMPILER
#endif

#include "nodewrapper.h"

#include <node_buffer.h>

#include <cmath>
#include <atomic>
#include <mutex>
#include <string>
#include <unordered_set>
#include <vector>

using nodebridge::NodeInstance;
using nodebridge::Outcome;
using v8::Local;
using v8::Value;

namespace {

// --- Limited API helpers (replacements for non-stable-ABI macros) ----------
// PySequence_Fast_GET_ITEM: `seq` is the list or tuple from PySequence_Fast.
inline PyObject* SeqFastItem(PyObject* seq, Py_ssize_t i) {  // borrowed
  return PyList_Check(seq) ? PyList_GetItem(seq, i) : PyTuple_GetItem(seq, i);
}
// (tp_alloc / tp_free wrappers: TypeAlloc / TypeFree below, next to the instance layout)

// ---------------------------------------------------------------------------
// Instance layout -- chosen by the stable-ABI flavour (Py_LIMITED_API)
//
//   InterpObj / NodeObj   a PyObject* seen as "an interpreter / a node object"
//   InterpData / NodeData our per-instance payload, always reached through D(handle)
//
//  * Py_LIMITED_API < 3.12  (cp310-abi3; built for 3.10 / 3.11 and used on any 3.10+ GIL
//    build): the classic layout `struct { PyObject_HEAD; Data d; }`. The headers of these
//    versions expose PyObject_HEAD; the payload is at a compile-time constant offset and
//    PyType_Spec.basicsize = sizeof(struct). Fastest possible access. (PyObject_HEAD is
//    not in the documented Limited API set, but it is stable in practice: ob_refcnt/ob_type
//    have the same size on every GIL build of 3.10..3.15.)
//  * Py_LIMITED_API >= 3.12 (cp312-abi3, and abi3t = cp315-abi3.abi3t): PEP 697. PyObject
//    is never embedded or dereferenced; PyType_Spec.basicsize is *negative* (= extra bytes
//    after the base layout) and the payload is found with PyObject_GetTypeData(). That call
//    costs ~2 ns, so the resulting offset is measured once, at the first allocation, and
//    cached (see tools/bench/layoutbench.c: cached offset == PyObject_HEAD speed). It is
//    valid for every instance because our types are not subclassable (no BASETYPE flag),
//    so all instances of a type share one layout; both types derive from `object`, hence
//    share one offset, which TypeAlloc verifies.
// The old "read object.__basicsize__ at run time" path is gone: it was only needed for a
// layout without PyObject_HEAD on < 3.12, and cp310-abi3 now uses PyObject_HEAD instead.
// ---------------------------------------------------------------------------
struct InterpObj;  // handle: PyObject* of a NodeInterpreter
struct NodeObj;    // handle: PyObject* of a NodeObject

struct InterpData {
  NodeInstance* inst;
  std::unordered_set<NodeObj*>* objects;  // live NodeObjects of this interpreter
  std::string* base_dir;
};

struct NodeData {
  InterpObj* interp;               // strong reference
  v8::Global<Value>* value;
  v8::Global<Value>* holder;       // `this` to use when called (may be null)
};

#if defined(Py_LIMITED_API) && Py_LIMITED_API + 0 >= 0x030C0000
#define NB_USE_TYPE_DATA 1  // PEP 697: PyType_Spec.basicsize < 0 + PyObject_GetTypeData
#else
#define NB_USE_TYPE_DATA 0  // PyObject_HEAD layout
#endif

#if NB_USE_TYPE_DATA
std::atomic<Py_ssize_t> g_data_offset{0};  // payload offset from the object start (0 = unknown)

// Value for PyType_Spec.basicsize for a payload of `payload` bytes.
inline int SpecBasicSize(size_t payload) { return -static_cast<int>(payload); }

inline void* PayloadOf(PyObject* obj) {
  return reinterpret_cast<char*>(obj) + g_data_offset.load(std::memory_order_relaxed);
}

// tp_alloc + measure/verify the payload offset (once; GetTypeData is only used here).
inline PyObject* TypeAlloc(PyTypeObject* type) {
  PyObject* o = reinterpret_cast<allocfunc>(PyType_GetSlot(type, Py_tp_alloc))(type, 0);
  if (!o) return nullptr;
  void* data = PyObject_GetTypeData(o, type);
  Py_ssize_t off = static_cast<char*>(data) - reinterpret_cast<char*>(o);
  Py_ssize_t known = g_data_offset.load(std::memory_order_relaxed);
  if (known == 0) {
    g_data_offset.store(off, std::memory_order_relaxed);
  } else if (known != off) {
    reinterpret_cast<freefunc>(PyType_GetSlot(type, Py_tp_free))(o);
    PyErr_SetString(PyExc_SystemError, "nodebridge: inconsistent instance data offset");
    return nullptr;
  }
  return o;
}
#else
struct InterpObj {
  PyObject_HEAD
  InterpData data;
};
struct NodeObj {
  PyObject_HEAD
  NodeData data;
};

inline int SpecBasicSize(size_t) = delete;  // (see the typed overloads below)
inline int SpecBasicSize(InterpObj*) { return static_cast<int>(sizeof(InterpObj)); }
inline int SpecBasicSize(NodeObj*) { return static_cast<int>(sizeof(NodeObj)); }

inline PyObject* TypeAlloc(PyTypeObject* type) {
  return reinterpret_cast<allocfunc>(PyType_GetSlot(type, Py_tp_alloc))(type, 0);
}
#endif
inline void TypeFree(PyTypeObject* type, void* self) {
  reinterpret_cast<freefunc>(PyType_GetSlot(type, Py_tp_free))(self);
}

inline PyObject* Obj(InterpObj* o) { return reinterpret_cast<PyObject*>(o); }
inline PyObject* Obj(NodeObj* o) { return reinterpret_cast<PyObject*>(o); }
#if NB_USE_TYPE_DATA
inline InterpData* D(InterpObj* o) { return static_cast<InterpData*>(PayloadOf(Obj(o))); }
inline NodeData* D(NodeObj* o) { return static_cast<NodeData*>(PayloadOf(Obj(o))); }
#else
inline InterpData* D(InterpObj* o) { return &o->data; }
inline NodeData* D(NodeObj* o) { return &o->data; }
#endif

// Per-module state (PEP 489 multi-phase init + PEP 573): the heap types, the exception
// class and the shared default interpreter live here, reachable from any instance via
// PyType_GetModuleState(Py_TYPE(obj)) -- no process-global PyObject pointers.
struct ModState {
  PyTypeObject* interp_type;
  PyTypeObject* nodeobj_type;
  PyObject* jserror;
  PyObject* default_interp;  // legacy run_js() interpreter, created lazily
};

inline ModState* State(PyObject* obj) {
  return static_cast<ModState*>(PyType_GetModuleState(Py_TYPE(obj)));
}
inline ModState* State(InterpObj* o) { return State(reinterpret_cast<PyObject*>(o)); }

// ---------------------------------------------------------------------------
// Thread safety
//
// Node.js / V8 / libuv are effectively single-threaded and the NodeInstance / NodeObject
// payloads (raw pointers, the live-object set) are not synchronised. Every Python-facing
// entry point therefore runs under one process-wide recursive lock (recursive because
// JS -> Python callbacks may call back into nodebridge on the same thread):
//   * GIL builds: the lock is normally uncontended; it also fixes a latent deadlock where
//     a second thread would block inside v8::Locker while holding the GIL.
//   * free-threaded builds (abi3t loaded by 3.15t): this is what makes Py_mod_gil =
//     Py_MOD_GIL_NOT_USED honest -- calls from several Python threads are serialised.
// If the lock is busy we wait with the thread state *detached* (PyEval_SaveThread), so we
// never block while holding the GIL (GIL builds) or while attached, which would stall a
// stop-the-world GC pause (free-threaded builds).
// tp_traverse is intentionally not locked (it only reads pointers and may run during a
// stop-the-world pause, where blocking is forbidden).
//
// tp_dealloc / tp_clear are NOT wrapped either: they run inside the cyclic GC, and
// detaching the thread state there (to wait for the lock) lets other threads run in the
// middle of a collection, which crashes CPython. Instead they *try* the lock; if it is
// busy, the V8 handles (or a whole NodeInstance) are queued in g_pending and released by
// the next thread that takes the lock (DrainPending, run from the outermost BridgeGuard).
// The per-interpreter live-object sets and that queue are protected by g_side_mutex, a
// plain mutex that is only ever held for a few pointer operations (never while calling
// Python or blocking on anything else), so it is safe to take while attached.
// ---------------------------------------------------------------------------
std::recursive_mutex g_bridge_mutex;
std::mutex g_side_mutex;
thread_local int g_bridge_depth = 0;

struct PendingRelease {
  InterpObj* interp;              // strong reference (owned by the queue), may be null
  v8::Global<Value>* value;
  v8::Global<Value>* holder;
  NodeInstance* inst;             // deferred NodeInstance teardown (interp == nullptr)
  std::unordered_set<NodeObj*>* objects;
  std::string* base_dir;
};
std::vector<PendingRelease> g_pending;

void DrainPending();  // needs D(), defined after the payload accessors

class BridgeGuard {
 public:
  BridgeGuard() {
    if (!g_bridge_mutex.try_lock()) {
      PyThreadState* ts = PyEval_SaveThread();
      g_bridge_mutex.lock();
      PyEval_RestoreThread(ts);
    }
    if (g_bridge_depth++ == 0) DrainPending();
  }
  ~BridgeGuard() {
    --g_bridge_depth;
    g_bridge_mutex.unlock();
  }
  BridgeGuard(const BridgeGuard&) = delete;
  BridgeGuard& operator=(const BridgeGuard&) = delete;
};

// Locked<f>::Call has f's exact signature and runs f under BridgeGuard; used in the
// slot / method / getset tables so no entry point can forget the lock.
template <auto F> struct Locked;
template <typename R, typename... A, R (*F)(A...)>
struct Locked<F> {
  static R Call(A... a) {
    BridgeGuard guard;
    return F(a...);
  }
};
#define NB_LOCKED(f) (&Locked<f>::Call)

constexpr int kMaxDepth = 64;

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------
bool CheckOpen(InterpObj* self) {
  if (D(self)->inst == nullptr || D(self)->inst->isolate() == nullptr) {
    PyErr_SetString(PyExc_RuntimeError, "NodeInterpreter is closed");
    return false;
  }
  if (!D(self)->inst->alive()) {
    PyErr_Format(PyExc_RuntimeError,
                 "NodeInterpreter has stopped (process.exit(%d) was called)",
                 D(self)->inst->exit_code());
    return false;
  }
  return true;
}

std::string Utf8(v8::Isolate* iso, Local<Value> v) {
  v8::String::Utf8Value s(iso, v);
  return *s ? std::string(*s, s.length()) : std::string();
}

PyObject* PyStr(const std::string& s) {
  return PyUnicode_DecodeUTF8(s.data(), static_cast<Py_ssize_t>(s.size()), "replace");
}

std::string GetStringProp(NodeInstance* inst, Local<v8::Object> o, const char* key) {
  Local<Value> v;
  if (!o->Get(inst->context(), inst->Str(key)).ToLocal(&v) || v->IsUndefined()) return "";
  return Utf8(inst->isolate(), v);
}

PyObject* WrapValue(InterpObj* self, Local<Value> v, Local<Value> holder);

// Set a Python exception from a failed Outcome. Always returns nullptr.
PyObject* RaiseOutcome(InterpObj* self, const Outcome& out) {
  NodeInstance* inst = D(self)->inst;
  if (out.status == Outcome::kJSError) {
    std::string name = "Error", message, stack;
    Outcome d = inst->CallHelper("describeError", {out.value});
    if (d.ok() && d.value->IsObject()) {
      Local<v8::Object> o = d.value.As<v8::Object>();
      name = GetStringProp(inst, o, "name");
      message = GetStringProp(inst, o, "message");
      stack = GetStringProp(inst, o, "stack");
    } else {
      stack = Utf8(inst->isolate(), out.value);
    }
    if (!out.message.empty()) stack = out.message + ": " + stack;
    PyObject* msg = PyStr(stack.empty() ? name + ": " + message : stack);
    PyObject* jserror = State(self)->jserror;
    if (!jserror) {  // module state already cleared (interpreter shutdown)
      Py_XDECREF(msg);
      PyErr_SetString(PyExc_RuntimeError, stack.empty() ? (name + ": " + message).c_str() : stack.c_str());
      return nullptr;
    }
    PyObject* exc = msg ? PyObject_CallFunctionObjArgs(jserror, msg, nullptr) : nullptr;
    Py_XDECREF(msg);
    if (!exc) return nullptr;
    PyObject* tmp;
    if ((tmp = PyStr(name))) { PyObject_SetAttrString(exc, "js_name", tmp); Py_DECREF(tmp); }
    if ((tmp = PyStr(message))) { PyObject_SetAttrString(exc, "js_message", tmp); Py_DECREF(tmp); }
    if ((tmp = PyStr(stack))) { PyObject_SetAttrString(exc, "js_stack", tmp); Py_DECREF(tmp); }
    if ((tmp = WrapValue(self, out.value, Local<Value>()))) {
      PyObject_SetAttrString(exc, "js_value", tmp);
      Py_DECREF(tmp);
    }
    PyErr_Clear();
    PyErr_SetObject(jserror, exc);
    Py_DECREF(exc);
    return nullptr;
  }
  PyErr_SetString(PyExc_RuntimeError,
                  out.message.empty() ? "nodebridge internal error" : out.message.c_str());
  return nullptr;
}

// ---- JS -> Python ---------------------------------------------------------
PyObject* WrapValue(InterpObj* self, Local<Value> v, Local<Value> holder) {
  v8::Isolate* iso = D(self)->inst->isolate();
  if (v.IsEmpty() || v->IsUndefined() || v->IsNull()) Py_RETURN_NONE;
  if (v->IsBoolean()) return PyBool_FromLong(v->IsTrue());
  if (v->IsNumber()) {
    double d = v.As<v8::Number>()->Value();
    if (std::isfinite(d) && d == std::trunc(d) && std::fabs(d) <= 9007199254740991.0 &&
        !(d == 0 && std::signbit(d))) {
      return PyLong_FromLongLong(static_cast<long long>(d));
    }
    return PyFloat_FromDouble(d);
  }
  if (v->IsString()) return PyStr(Utf8(iso, v));
  if (v->IsBigInt()) {
    std::string s = Utf8(iso, v);
    return PyLong_FromString(s.c_str(), nullptr, 10);
  }
  NodeObj* o = reinterpret_cast<NodeObj*>(TypeAlloc(State(self)->nodeobj_type));  // zeroed + GC-tracked
  if (!o) return nullptr;
  Py_INCREF(Obj(self));
  D(o)->interp = self;
  D(o)->value = new v8::Global<Value>(iso, v);
  D(o)->holder = holder.IsEmpty() ? nullptr : new v8::Global<Value>(iso, holder);
  {
    std::lock_guard<std::mutex> side(g_side_mutex);
    D(self)->objects->insert(o);
  }
  return reinterpret_cast<PyObject*>(o);
}

PyObject* ToPython(InterpObj* self, Local<Value> v, int depth) {
  NodeInstance* inst = D(self)->inst;
  Local<v8::Context> ctx = inst->context();
  if (depth > kMaxDepth || !v->IsObject() || v->IsFunction())
    return WrapValue(self, v, Local<Value>());
  Local<v8::Object> obj = v.As<v8::Object>();
  if (v->IsArray()) {
    Local<v8::Array> arr = v.As<v8::Array>();
    uint32_t n = arr->Length();
    PyObject* list = PyList_New(n);
    if (!list) return nullptr;
    for (uint32_t i = 0; i < n; ++i) {
      Outcome e = inst->GetProperty(arr, v8::Integer::NewFromUnsigned(inst->isolate(), i));
      if (!e.ok()) { Py_DECREF(list); return RaiseOutcome(self, e); }
      PyObject* item = ToPython(self, e.value, depth + 1);
      if (!item) { Py_DECREF(list); return nullptr; }
      PyList_SetItem(list, i, item);  // steals `item`
    }
    return list;
  }
  std::string ctor = Utf8(inst->isolate(), obj->GetConstructorName());
  if (ctor != "Object") return WrapValue(self, v, Local<Value>());
  Local<v8::Array> keys;
  if (!obj->GetOwnPropertyNames(ctx).ToLocal(&keys)) return WrapValue(self, v, Local<Value>());
  PyObject* dict = PyDict_New();
  if (!dict) return nullptr;
  for (uint32_t i = 0; i < keys->Length(); ++i) {
    Local<Value> k;
    if (!keys->Get(ctx, i).ToLocal(&k)) continue;
    Outcome e = inst->GetProperty(obj, k);
    if (!e.ok()) { Py_DECREF(dict); return RaiseOutcome(self, e); }
    PyObject* pk = PyStr(Utf8(inst->isolate(), k));
    PyObject* pv = pk ? ToPython(self, e.value, depth + 1) : nullptr;
    if (!pv || PyDict_SetItem(dict, pk, pv) < 0) {
      Py_XDECREF(pk); Py_XDECREF(pv); Py_DECREF(dict);
      return nullptr;
    }
    Py_DECREF(pk);
    Py_DECREF(pv);
  }
  return dict;
}

// ---- Python -> JS ---------------------------------------------------------
bool ToJS(InterpObj* self, PyObject* o, Local<Value>* out, int depth = 0) {
  NodeInstance* inst = D(self)->inst;
  v8::Isolate* iso = inst->isolate();
  Local<v8::Context> ctx = inst->context();
  if (depth > kMaxDepth) {
    PyErr_SetString(PyExc_ValueError, "object too deeply nested to convert to JavaScript");
    return false;
  }
  if (o == Py_None) { *out = v8::Null(iso); return true; }
  if (PyBool_Check(o)) { *out = v8::Boolean::New(iso, o == Py_True); return true; }
  if (PyLong_Check(o)) {
    int overflow = 0;
    long long ll = PyLong_AsLongLongAndOverflow(o, &overflow);
    if (ll == -1 && PyErr_Occurred()) return false;
    if (!overflow && ll >= -9007199254740991LL && ll <= 9007199254740991LL) {
      *out = v8::Number::New(iso, static_cast<double>(ll));
    } else if (!overflow) {
      *out = v8::BigInt::New(iso, ll);
    } else {
      PyObject* s = PyObject_Str(o);
      if (!s) return false;
      Local<Value> big_ctor, arg = inst->Str(PyUnicode_AsUTF8AndSize(s, nullptr));
      Py_DECREF(s);
      std::vector<Local<Value>> args = {arg};
      if (!inst->global()->Get(ctx, inst->Str("BigInt")).ToLocal(&big_ctor)) return false;
      Outcome r = inst->Call(big_ctor, v8::Undefined(iso), args);
      if (!r.ok()) { RaiseOutcome(self, r); return false; }
      *out = r.value;
    }
    return true;
  }
  if (PyFloat_Check(o)) { *out = v8::Number::New(iso, PyFloat_AsDouble(o)); return true; }
  if (PyUnicode_Check(o)) {
    Py_ssize_t n;
    const char* s = PyUnicode_AsUTF8AndSize(o, &n);
    if (!s) return false;
    *out = inst->Str(std::string(s, n));
    return true;
  }
  if (PyBytes_Check(o) || PyByteArray_Check(o)) {
    char* data;
    Py_ssize_t n;
    if (PyBytes_Check(o)) {
      data = PyBytes_AsString(o);
      n = PyBytes_Size(o);
    } else {
      data = PyByteArray_AsString(o);
      n = PyByteArray_Size(o);
    }
    if (!data || n < 0) return false;
    Local<v8::Object> buf;
    if (!node::Buffer::Copy(iso, data, n).ToLocal(&buf)) {
      PyErr_SetString(PyExc_MemoryError, "cannot allocate Buffer");
      return false;
    }
    *out = buf;
    return true;
  }
  if (PyObject_TypeCheck(o, State(self)->nodeobj_type)) {
    NodeObj* n = reinterpret_cast<NodeObj*>(o);
    if (D(n)->interp != self) {
      PyErr_SetString(PyExc_ValueError,
                      "NodeObject belongs to a different NodeInterpreter (interpreters are isolated)");
      return false;
    }
    if (!D(n)->value) {
      PyErr_SetString(PyExc_ValueError, "NodeObject has been released");
      return false;
    }
    *out = D(n)->value->Get(iso);
    return true;
  }
  if (PyList_Check(o) || PyTuple_Check(o)) {
    PyObject* seq = PySequence_Fast(o, "expected a sequence");
    if (!seq) return false;
    Py_ssize_t n = PySequence_Size(seq);
    Local<v8::Array> arr = v8::Array::New(iso, static_cast<int>(n));
    for (Py_ssize_t i = 0; i < n; ++i) {
      Local<Value> item;
      if (!ToJS(self, SeqFastItem(seq, i), &item, depth + 1) ||
          arr->Set(ctx, static_cast<uint32_t>(i), item).IsNothing()) {
        Py_DECREF(seq);
        if (!PyErr_Occurred()) PyErr_SetString(PyExc_RuntimeError, "array conversion failed");
        return false;
      }
    }
    Py_DECREF(seq);
    *out = arr;
    return true;
  }
  if (PyDict_Check(o)) {
    Local<v8::Object> obj = v8::Object::New(iso);
    PyObject *k, *val;
    Py_ssize_t pos = 0;
    while (PyDict_Next(o, &pos, &k, &val)) {
      PyObject* ks = PyObject_Str(k);
      if (!ks) return false;
      Local<Value> jv;
      bool ok = ToJS(self, val, &jv, depth + 1);
      if (ok) ok = obj->Set(ctx, inst->Str(PyUnicode_AsUTF8AndSize(ks, nullptr)), jv).IsJust();
      Py_DECREF(ks);
      if (!ok) {
        if (!PyErr_Occurred()) PyErr_SetString(PyExc_RuntimeError, "object conversion failed");
        return false;
      }
    }
    *out = obj;
    return true;
  }
  // tp_name is not accessible through the Limited API; use type.__name__.
  PyObject* tname = PyObject_GetAttrString(reinterpret_cast<PyObject*>(Py_TYPE(o)), "__name__");
  PyErr_Clear();
  PyErr_Format(PyExc_TypeError, "cannot convert Python object of type '%S' to JavaScript",
               tname ? tname : Py_None);
  Py_XDECREF(tname);
  return false;
}

bool KeyToJS(InterpObj* self, PyObject* key, Local<Value>* out) {
  if (PyLong_Check(key) && !PyBool_Check(key)) {
    long long i = PyLong_AsLongLong(key);
    if (i == -1 && PyErr_Occurred()) return false;
    *out = v8::Number::New(D(self)->inst->isolate(), static_cast<double>(i));
    return true;
  }
  if (PyUnicode_Check(key)) return ToJS(self, key, out);
  if (PyObject_TypeCheck(key, State(self)->nodeobj_type)) return ToJS(self, key, out);  // e.g. Symbol
  PyErr_SetString(PyExc_TypeError, "JavaScript property keys must be str or int");
  return false;
}

// ---------------------------------------------------------------------------
// NodeInterpreter
// ---------------------------------------------------------------------------
void ReleaseHandles(NodeInstance* inst, v8::Global<Value>* value, v8::Global<Value>* holder) {
  if ((value || holder) && inst && inst->isolate()) {
    NodeInstance::Scope scope(inst);
    if (value) value->Reset();
    if (holder) holder->Reset();
  }
  delete value;
  delete holder;
}

// Called with g_bridge_mutex held. Releasing an entry may drop the last reference to an
// interpreter (Interp_dealloc), which can queue more work, hence the loop.
void DrainPending() {
  for (;;) {
    std::vector<PendingRelease> work;
    {
      std::lock_guard<std::mutex> side(g_side_mutex);
      if (g_pending.empty()) return;
      work.swap(g_pending);
    }
    for (PendingRelease& p : work) {
      if (p.interp) {
        ReleaseHandles(D(p.interp)->inst, p.value, p.holder);
        Py_DECREF(Obj(p.interp));
      } else {
        delete p.inst;  // NodeInstance::Close()
        delete p.objects;
        delete p.base_dir;
      }
    }
  }
}

void InterpRelease(InterpObj* self) {
  if (!D(self)->inst) return;
  DrainPending();  // queued handles may belong to this isolate
  if (D(self)->inst->isolate() != nullptr) {
    NodeInstance::Scope scope(D(self)->inst);
    std::lock_guard<std::mutex> side(g_side_mutex);
    for (NodeObj* o : *D(self)->objects) {
      if (D(o)->value) { D(o)->value->Reset(); delete D(o)->value; D(o)->value = nullptr; }
      if (D(o)->holder) { D(o)->holder->Reset(); delete D(o)->holder; D(o)->holder = nullptr; }
    }
  }
  delete D(self)->inst;  // NodeInstance::Close()
  D(self)->inst = nullptr;
}

PyObject* Interp_new(PyTypeObject* type, PyObject* args, PyObject* kwargs) {
  static const char* kwlist[] = {"cwd", "argv", "exec_argv", nullptr};
  PyObject *cwd = Py_None, *argv = Py_None, *exec_argv = Py_None;
  if (!PyArg_ParseTupleAndKeywords(args, kwargs, "|OOO:NodeInterpreter",
                                   const_cast<char**>(kwlist), &cwd, &argv, &exec_argv))
    return nullptr;

  std::string base;
  if (cwd == Py_None) {
    PyObject* os = PyImport_ImportModule("os");
    PyObject* d = os ? PyObject_CallMethod(os, "getcwd", nullptr) : nullptr;
    Py_XDECREF(os);
    if (!d) return nullptr;
    base = PyUnicode_AsUTF8AndSize(d, nullptr);
    Py_DECREF(d);
  } else {
    PyObject* p = PyOS_FSPath(cwd);
    if (!p) return nullptr;
    PyObject* osp = PyImport_ImportModule("os.path");
    PyObject* abs = osp ? PyObject_CallMethod(osp, "abspath", "O", p) : nullptr;
    Py_XDECREF(osp);
    Py_DECREF(p);
    if (!abs) return nullptr;
    if (!PyUnicode_Check(abs)) {
      Py_DECREF(abs);
      PyErr_SetString(PyExc_TypeError, "cwd must be a str path");
      return nullptr;
    }
    base = PyUnicode_AsUTF8AndSize(abs, nullptr);
    Py_DECREF(abs);
  }

  auto to_list = [](PyObject* o, std::vector<std::string>* out) -> bool {
    if (o == Py_None) return true;
    PyObject* seq = PySequence_Fast(o, "argv/exec_argv must be a sequence of str");
    if (!seq) return false;
    for (Py_ssize_t i = 0, n = PySequence_Size(seq); i < n; ++i) {
      PyObject* it = SeqFastItem(seq, i);
      const char* s = PyUnicode_Check(it) ? PyUnicode_AsUTF8AndSize(it, nullptr) : nullptr;
      if (!s) {
        Py_DECREF(seq);
        if (!PyErr_Occurred()) PyErr_SetString(PyExc_TypeError, "argv items must be str");
        return false;
      }
      out->push_back(s);
    }
    Py_DECREF(seq);
    return true;
  };
  std::vector<std::string> a, ea;
  if (!to_list(argv, &a) || !to_list(exec_argv, &ea)) return nullptr;

  std::string error;
  std::unique_ptr<NodeInstance> inst = NodeInstance::Create(base, a, ea, &error);
  if (!inst) {
    PyErr_SetString(PyExc_RuntimeError, error.c_str());
    return nullptr;
  }
  InterpObj* self = reinterpret_cast<InterpObj*>(TypeAlloc(type));
  if (!self) return nullptr;
  D(self)->inst = inst.release();
  D(self)->objects = new std::unordered_set<NodeObj*>();
  D(self)->base_dir = new std::string(base);
  return reinterpret_cast<PyObject*>(self);
}

// Not wrapped in NB_LOCKED (see "Thread safety"): never blocks, may defer the teardown.
void Interp_dealloc(InterpObj* self) {
  PyObject_GC_UnTrack(self);
  if (g_bridge_mutex.try_lock()) {
    ++g_bridge_depth;
    InterpRelease(self);
    delete D(self)->objects;
    delete D(self)->base_dir;
    --g_bridge_depth;
    g_bridge_mutex.unlock();
  } else {
    std::lock_guard<std::mutex> side(g_side_mutex);
    g_pending.push_back({nullptr, nullptr, nullptr, D(self)->inst, D(self)->objects, D(self)->base_dir});
  }
  D(self)->inst = nullptr;
  D(self)->objects = nullptr;
  D(self)->base_dir = nullptr;
  PyTypeObject* tp = Py_TYPE(Obj(self));
  TypeFree(tp, self);
  Py_DECREF(tp);
}

int Interp_traverse(InterpObj* self, visitproc visit, void* arg) {
  Py_VISIT(Py_TYPE(Obj(self)));
  return 0;
}

PyObject* Interp_run(InterpObj* self, PyObject* args, PyObject* kwargs) {
  static const char* kwlist[] = {"code", "filename", "await_result", nullptr};
  PyObject* code_obj;
  const char* filename = nullptr;
  int await_result = 0;
  // No '#' formats here: with Py_LIMITED_API < 3.13 and >= 3.13 headers there is no
  // PY_SSIZE_T_CLEAN redirection any more, so CPython 3.10-3.12 would reject them
  // ("PY_SSIZE_T_CLEAN macro must be defined for '#' formats").
  if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|zp:run", const_cast<char**>(kwlist),
                                   &code_obj, &filename, &await_result))
    return nullptr;
  const char* code = nullptr;
  Py_ssize_t code_len = 0;
  if (PyUnicode_Check(code_obj)) {
    code = PyUnicode_AsUTF8AndSize(code_obj, &code_len);
  } else if (PyBytes_Check(code_obj)) {
    code = PyBytes_AsString(code_obj);
    code_len = PyBytes_Size(code_obj);
  } else {
    PyErr_SetString(PyExc_TypeError, "run() argument 'code' must be str or bytes");
    return nullptr;
  }
  if (!code) return nullptr;
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(D(self)->inst);
  Outcome out = D(self)->inst->Run(std::string(code, code_len), filename ? filename : "",
                                await_result != 0);
  if (!out.ok()) return RaiseOutcome(self, out);
  return WrapValue(self, out.value, Local<Value>());
}

PyObject* Interp_get(InterpObj* self, PyObject* args) {
  const char* name;
  PyObject* dflt = nullptr;
  if (!PyArg_ParseTuple(args, "s|O:get", &name, &dflt)) return nullptr;
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(D(self)->inst);
  Outcome out = D(self)->inst->CallHelper("lookup", {D(self)->inst->Str(name)});
  if (!out.ok()) return RaiseOutcome(self, out);
  Local<v8::Object> r = out.value.As<v8::Object>();
  Local<Value> found, value;
  Local<v8::Context> ctx = scope.context();
  if (!r->Get(ctx, D(self)->inst->Str("found")).ToLocal(&found) || !found->IsTrue()) {
    if (dflt) { Py_INCREF(dflt); return dflt; }
    PyErr_Format(PyExc_KeyError, "'%s' is not defined in this NodeInterpreter", name);
    return nullptr;
  }
  if (!r->Get(ctx, D(self)->inst->Str("value")).ToLocal(&value)) Py_RETURN_NONE;
  return WrapValue(self, value, D(self)->inst->global());
}

PyObject* Interp_set(InterpObj* self, PyObject* args) {
  const char* name;
  PyObject* value;
  if (!PyArg_ParseTuple(args, "sO:set", &name, &value)) return nullptr;
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(D(self)->inst);
  Local<Value> jv;
  if (!ToJS(self, value, &jv)) return nullptr;
  Outcome out = D(self)->inst->CallHelper("assign", {D(self)->inst->Str(name), jv});
  if (!out.ok()) return RaiseOutcome(self, out);
  Py_RETURN_NONE;
}

PyObject* Interp_subscript(InterpObj* self, PyObject* key) {
  PyObject* args = PyTuple_Pack(1, key);
  if (!args) return nullptr;
  PyObject* r = Interp_get(self, args);
  Py_DECREF(args);
  return r;
}

int Interp_ass_subscript(InterpObj* self, PyObject* key, PyObject* value) {
  if (!value) {
    PyErr_SetString(PyExc_TypeError, "deleting globals is not supported; run 'delete x' instead");
    return -1;
  }
  PyObject* args = PyTuple_Pack(2, key, value);
  if (!args) return -1;
  PyObject* r = Interp_set(self, args);
  Py_DECREF(args);
  if (!r) return -1;
  Py_DECREF(r);
  return 0;
}

int Interp_contains(InterpObj* self, PyObject* key) {
  if (!PyUnicode_Check(key)) return 0;
  if (!CheckOpen(self)) return -1;
  NodeInstance::Scope scope(D(self)->inst);
  Outcome out = D(self)->inst->CallHelper("lookup", {D(self)->inst->Str(PyUnicode_AsUTF8AndSize(key, nullptr))});
  if (!out.ok()) { RaiseOutcome(self, out); return -1; }
  Local<Value> found;
  if (!out.value.As<v8::Object>()->Get(scope.context(), D(self)->inst->Str("found")).ToLocal(&found))
    return 0;
  return found->IsTrue() ? 1 : 0;
}

PyObject* Interp_keys(InterpObj* self, PyObject*) {
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(D(self)->inst);
  Outcome out = D(self)->inst->CallHelper("globalNames", {});
  if (!out.ok()) return RaiseOutcome(self, out);
  return ToPython(self, out.value, 0);
}

PyObject* Interp_globals(InterpObj* self, PyObject*) {
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(D(self)->inst);
  Outcome names = D(self)->inst->CallHelper("globalNames", {});
  if (!names.ok()) return RaiseOutcome(self, names);
  Local<v8::Array> arr = names.value.As<v8::Array>();
  Local<v8::Object> global = D(self)->inst->global();
  Local<v8::Context> ctx = scope.context();
  PyObject* dict = PyDict_New();
  if (!dict) return nullptr;
  for (uint32_t i = 0; i < arr->Length(); ++i) {
    Local<Value> k;
    if (!arr->Get(ctx, i).ToLocal(&k)) continue;
    Outcome v = D(self)->inst->GetProperty(global, k);
    if (!v.ok()) continue;
    PyObject* pk = PyStr(Utf8(D(self)->inst->isolate(), k));
    PyObject* pv = pk ? WrapValue(self, v.value, global) : nullptr;
    if (pv) PyDict_SetItem(dict, pk, pv);
    Py_XDECREF(pk);
    Py_XDECREF(pv);
    PyErr_Clear();
  }
  return dict;
}

PyObject* Interp_require(InterpObj* self, PyObject* args) {
  const char* spec;
  if (!PyArg_ParseTuple(args, "s:require", &spec)) return nullptr;
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(D(self)->inst);
  Outcome out = D(self)->inst->CallHelper("require", {D(self)->inst->Str(spec)});
  if (!out.ok()) return RaiseOutcome(self, out);
  return WrapValue(self, out.value, Local<Value>());
}

PyObject* Interp_import_module(InterpObj* self, PyObject* args) {
  const char* spec;
  if (!PyArg_ParseTuple(args, "s:import_module", &spec)) return nullptr;
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(D(self)->inst);
  // importModule() returns settle(import(spec)): wait for it, then unpack.
  Outcome out = D(self)->inst->CallHelper("importModule", {D(self)->inst->Str(spec)});
  if (out.ok()) out = D(self)->inst->Await(out.value);
  if (out.ok() && out.value->IsObject()) {
    Local<v8::Object> s = out.value.As<v8::Object>();
    Local<Value> ok, v;
    Local<v8::Context> ctx = scope.context();
    if (s->Get(ctx, D(self)->inst->Str("ok")).ToLocal(&ok)) {
      bool success = ok->IsTrue();
      if (!s->Get(ctx, D(self)->inst->Str(success ? "value" : "error")).ToLocal(&v))
        v = v8::Undefined(D(self)->inst->isolate());
      out.status = success ? Outcome::kOk : Outcome::kJSError;
      out.value = v;
    }
  }
  if (!out.ok()) return RaiseOutcome(self, out);
  return WrapValue(self, out.value, Local<Value>());
}

PyObject* Interp_spin(InterpObj* self, PyObject*) {
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(D(self)->inst);
  Outcome out = D(self)->inst->SpinEventLoop();
  if (!out.ok()) return RaiseOutcome(self, out);
  Py_RETURN_NONE;
}

PyObject* Interp_close(InterpObj* self, PyObject*) {
  InterpRelease(self);
  Py_RETURN_NONE;
}

PyObject* Interp_enter(InterpObj* self, PyObject*) {
  if (!CheckOpen(self)) return nullptr;
  Py_INCREF(Obj(self));
  return reinterpret_cast<PyObject*>(self);
}

PyObject* Interp_exit(InterpObj* self, PyObject*) {
  InterpRelease(self);
  Py_RETURN_FALSE;
}

PyObject* Interp_get_closed(InterpObj* self, void*) {
  return PyBool_FromLong(D(self)->inst == nullptr || !D(self)->inst->alive());
}

PyObject* Interp_get_cwd(InterpObj* self, void*) { return PyStr(*D(self)->base_dir); }

PyObject* Interp_get_exit_code(InterpObj* self, void*) {
  if (D(self)->inst && !D(self)->inst->alive() && D(self)->inst->isolate()) {
    return PyLong_FromLong(D(self)->inst->exit_code());
  }
  Py_RETURN_NONE;
}

PyObject* Interp_repr(InterpObj* self) {
  return PyUnicode_FromFormat("<nodebridge.NodeInterpreter cwd='%s'%s>",
                              D(self)->base_dir->c_str(),
                              (D(self)->inst && D(self)->inst->alive()) ? "" : " closed");
}

PyMethodDef Interp_methods[] = {
    {"run", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_run), METH_VARARGS | METH_KEYWORDS,
     "run(code, filename=None, await_result=False)\n\n"
     "Run JavaScript in this interpreter's global namespace and return the completion value.\n"
     "Supports static `import`/`export`, top-level await and dynamic import()."},
    {"get", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_get), METH_VARARGS, "get(name[, default]) -> global value"},
    {"set", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_set), METH_VARARGS, "set(name, value): assign a global"},
    {"keys", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_keys), METH_NOARGS, "enumerable global property names"},
    {"globals", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_globals), METH_NOARGS, "dict of enumerable globals"},
    {"require", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_require), METH_VARARGS, "CommonJS require(spec)"},
    {"import_module", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_import_module), METH_VARARGS,
     "await import(spec) and return the module namespace"},
    {"spin_event_loop", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_spin), METH_NOARGS,
     "run pending timers/I-O until the event loop is empty"},
    {"close", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_close), METH_NOARGS, "dispose the Node.js environment"},
    {"__enter__", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_enter), METH_NOARGS, nullptr},
    {"__exit__", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_exit), METH_VARARGS, nullptr},
    {nullptr, nullptr, 0, nullptr}};

PyGetSetDef Interp_getset[] = {
    {"closed", (getter)(void (*)(void))NB_LOCKED(Interp_get_closed), nullptr, "True once closed or stopped", nullptr},
    {"cwd", (getter)(void (*)(void))NB_LOCKED(Interp_get_cwd), nullptr, "base directory for module resolution", nullptr},
    {"exit_code", (getter)(void (*)(void))NB_LOCKED(Interp_get_exit_code), nullptr, "process.exit() code, if stopped",
     nullptr},
    {nullptr, nullptr, nullptr, nullptr, nullptr}};

PyType_Slot Interp_slots[] = {
    {Py_tp_new, (void*)NB_LOCKED(Interp_new)},
    {Py_tp_dealloc, (void*)Interp_dealloc},
    {Py_tp_traverse, (void*)Interp_traverse},
    {Py_tp_methods, Interp_methods},
    {Py_tp_getset, Interp_getset},
    {Py_tp_repr, (void*)NB_LOCKED(Interp_repr)},
    {Py_mp_subscript, (void*)NB_LOCKED(Interp_subscript)},
    {Py_mp_ass_subscript, (void*)NB_LOCKED(Interp_ass_subscript)},
    {Py_sq_contains, (void*)NB_LOCKED(Interp_contains)},
    {Py_tp_doc, (void*)"NodeInterpreter(cwd=None, argv=None, exec_argv=None)\n\n"
                       "An independent Node.js environment (own V8 isolate, context and event loop).\n"
                       "All code run on one interpreter shares one global namespace; different\n"
                       "interpreters are isolated. `cwd` is the base directory used to resolve\n"
                       "relative and bare import/require specifiers (default: os.getcwd())."},
    {0, nullptr}};

PyType_Spec Interp_spec = {"nodebridge.NodeInterpreter", 0 /* set in Module_exec */, 0,
                           Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC | Py_TPFLAGS_IMMUTABLETYPE,
                           Interp_slots};

// ---------------------------------------------------------------------------
// NodeObject
// ---------------------------------------------------------------------------
bool NodeObjCheck(NodeObj* self) {
  if (!D(self)->interp) {
    PyErr_SetString(PyExc_RuntimeError, "NodeObject has been released");
    return false;
  }
  if (!CheckOpen(D(self)->interp)) return false;
  if (!D(self)->value) {
    PyErr_SetString(PyExc_RuntimeError, "NodeObject has been released");
    return false;
  }
  return true;
}

void NodeObjRelease(NodeObj* self) {
  InterpObj* interp = D(self)->interp;
  if (interp && D(interp)->inst && D(interp)->inst->isolate() && (D(self)->value || D(self)->holder)) {
    NodeInstance::Scope scope(D(interp)->inst);
    if (D(self)->value) D(self)->value->Reset();
    if (D(self)->holder) D(self)->holder->Reset();
  }
  delete D(self)->value;
  delete D(self)->holder;
  D(self)->value = nullptr;
  D(self)->holder = nullptr;
}

// Detach a NodeObject from its interpreter without ever blocking on g_bridge_mutex
// (used by tp_dealloc / tp_clear, which run inside the GC; see "Thread safety").
void NodeObjDetach(NodeObj* self) {
  InterpObj* interp = D(self)->interp;
  if (!interp) {
    NodeObjRelease(self);  // no interpreter: nothing V8-side can be alive
    return;
  }
  if (g_bridge_mutex.try_lock()) {
    ++g_bridge_depth;
    {
      std::lock_guard<std::mutex> side(g_side_mutex);
      if (D(interp)->objects) D(interp)->objects->erase(self);
    }
    NodeObjRelease(self);
    D(self)->interp = nullptr;
    --g_bridge_depth;
    g_bridge_mutex.unlock();
    Py_DECREF(Obj(interp));
    return;
  }
  // Busy: hand the handles (and our reference to the interpreter) to the queue. Read them
  // under g_side_mutex, because InterpRelease resets them under the same mutex.
  std::lock_guard<std::mutex> side(g_side_mutex);
  if (D(interp)->objects) D(interp)->objects->erase(self);
  g_pending.push_back({interp, D(self)->value, D(self)->holder, nullptr, nullptr, nullptr});
  D(self)->value = nullptr;
  D(self)->holder = nullptr;
  D(self)->interp = nullptr;
}

// Not wrapped in NB_LOCKED (see "Thread safety").
void NodeObj_dealloc(NodeObj* self) {
  PyObject_GC_UnTrack(self);
  NodeObjDetach(self);
  PyTypeObject* tp = Py_TYPE(Obj(self));
  TypeFree(tp, self);
  Py_DECREF(tp);
}

// GC: a NodeObject owns a strong reference to its interpreter (and, as a heap type
// instance, to its type), so it takes part in cyclic GC.
int NodeObj_traverse(NodeObj* self, visitproc visit, void* arg) {
  Py_VISIT(Py_TYPE(Obj(self)));
  Py_VISIT(reinterpret_cast<PyObject*>(D(self)->interp));
  return 0;
}

// Not wrapped in NB_LOCKED (see "Thread safety").
int NodeObj_clear(NodeObj* self) {
  NodeObjDetach(self);  // drop the V8 handles while the interpreter is still reachable
  return 0;
}

PyObject* NodeObj_getitem_impl(NodeObj* self, PyObject* key, bool attr) {
  if (!NodeObjCheck(self)) return nullptr;
  NodeInstance* inst = D(D(self)->interp)->inst;
  NodeInstance::Scope scope(inst);
  Local<Value> k;
  if (!KeyToJS(D(self)->interp, key, &k)) return nullptr;
  Local<Value> obj = D(self)->value->Get(inst->isolate());
  if (attr) {
    Outcome has = inst->HasProperty(obj, k);
    if (!has.ok()) return RaiseOutcome(D(self)->interp, has);
    if (!has.value->IsTrue()) {
      PyErr_Format(PyExc_AttributeError, "JavaScript object has no property %R", key);
      return nullptr;
    }
  }
  Outcome out = inst->GetProperty(obj, k);
  if (!out.ok()) return RaiseOutcome(D(self)->interp, out);
  return WrapValue(D(self)->interp, out.value, obj);
}

PyObject* NodeObj_get(NodeObj* self, PyObject* args) {
  PyObject* key;
  if (!PyArg_ParseTuple(args, "O:get", &key)) return nullptr;
  return NodeObj_getitem_impl(self, key, false);
}

PyObject* NodeObj_subscript(NodeObj* self, PyObject* key) {
  return NodeObj_getitem_impl(self, key, false);
}

int NodeObj_setitem_impl(NodeObj* self, PyObject* key, PyObject* value) {
  if (!NodeObjCheck(self)) return -1;
  NodeInstance* inst = D(D(self)->interp)->inst;
  NodeInstance::Scope scope(inst);
  Local<Value> k, v;
  if (!KeyToJS(D(self)->interp, key, &k)) return -1;
  if (!value) {
    PyErr_SetString(PyExc_TypeError, "deleting JavaScript properties is not supported");
    return -1;
  }
  if (!ToJS(D(self)->interp, value, &v)) return -1;
  Outcome out = inst->SetProperty(D(self)->value->Get(inst->isolate()), k, v);
  if (!out.ok()) { RaiseOutcome(D(self)->interp, out); return -1; }
  return 0;
}

PyObject* NodeObj_set(NodeObj* self, PyObject* args) {
  PyObject *key, *value;
  if (!PyArg_ParseTuple(args, "OO:set", &key, &value)) return nullptr;
  if (NodeObj_setitem_impl(self, key, value) < 0) return nullptr;
  Py_RETURN_NONE;
}

PyObject* NodeObj_call_impl(NodeObj* self, PyObject* args, PyObject* kwargs, bool wait) {
  if (kwargs && PyDict_Size(kwargs) > 0) {
    PyErr_SetString(PyExc_TypeError, "JavaScript functions do not take keyword arguments");
    return nullptr;
  }
  if (!NodeObjCheck(self)) return nullptr;
  NodeInstance* inst = D(D(self)->interp)->inst;
  NodeInstance::Scope scope(inst);
  std::vector<Local<Value>> argv;
  for (Py_ssize_t i = 0; i < PyTuple_Size(args); ++i) {
    Local<Value> v;
    if (!ToJS(D(self)->interp, PyTuple_GetItem(args, i), &v)) return nullptr;
    argv.push_back(v);
  }
  Local<Value> recv = D(self)->holder ? D(self)->holder->Get(inst->isolate())
                                   : Local<Value>(v8::Undefined(inst->isolate()));
  Outcome out = inst->Call(D(self)->value->Get(inst->isolate()), recv, argv, wait);
  if (!out.ok()) return RaiseOutcome(D(self)->interp, out);
  return WrapValue(D(self)->interp, out.value, Local<Value>());
}

PyObject* NodeObj_call(NodeObj* self, PyObject* args, PyObject* kwargs) {
  return NodeObj_call_impl(self, args, kwargs, false);
}

PyObject* NodeObj_call_method(NodeObj* self, PyObject* args) {
  return NodeObj_call_impl(self, args, nullptr, false);
}

PyObject* NodeObj_wait(NodeObj* self, PyObject*) {
  if (!NodeObjCheck(self)) return nullptr;
  NodeInstance* inst = D(D(self)->interp)->inst;
  NodeInstance::Scope scope(inst);
  Outcome out = inst->Await(D(self)->value->Get(inst->isolate()));
  if (!out.ok()) return RaiseOutcome(D(self)->interp, out);
  return WrapValue(D(self)->interp, out.value, Local<Value>());
}

PyObject* NodeObj_release(NodeObj* self, PyObject*) {
  NodeObjRelease(self);
  Py_RETURN_NONE;
}

PyObject* NodeObj_to_python(NodeObj* self, PyObject*) {
  if (!NodeObjCheck(self)) return nullptr;
  NodeInstance::Scope scope(D(D(self)->interp)->inst);
  return ToPython(D(self)->interp, D(self)->value->Get(D(D(self)->interp)->inst->isolate()), 0);
}

PyObject* NodeObj_keys(NodeObj* self, PyObject*) {
  if (!NodeObjCheck(self)) return nullptr;
  NodeInstance* inst = D(D(self)->interp)->inst;
  NodeInstance::Scope scope(inst);
  Local<Value> v = D(self)->value->Get(inst->isolate());
  Local<v8::Array> keys;
  if (!v->IsObject() ||
      !v.As<v8::Object>()->GetOwnPropertyNames(scope.context()).ToLocal(&keys)) {
    return PyList_New(0);
  }
  return ToPython(D(self)->interp, keys, 0);
}

PyObject* NodeObj_helper_string(NodeObj* self, const char* helper) {
  if (!D(self)->interp || !D(D(self)->interp)->inst || !D(D(self)->interp)->inst->alive() || !D(self)->value)
    return PyUnicode_FromString("<NodeObject (released)>");
  NodeInstance* inst = D(D(self)->interp)->inst;
  NodeInstance::Scope scope(inst);
  Outcome out = inst->CallHelper(helper, {D(self)->value->Get(inst->isolate())});
  if (!out.ok()) return RaiseOutcome(D(self)->interp, out);
  return PyStr(Utf8(inst->isolate(), out.value));
}

PyObject* NodeObj_repr(NodeObj* self) {
  PyObject* s = NodeObj_helper_string(self, "inspect");
  if (!s) return nullptr;
  PyObject* r = PyUnicode_FromFormat("<NodeObject %U>", s);
  Py_DECREF(s);
  return r;
}

PyObject* NodeObj_str(NodeObj* self) { return NodeObj_helper_string(self, "toString"); }

PyObject* NodeObj_get_typeof(NodeObj* self, void*) {
  return NodeObj_helper_string(self, "typeOf");
}

PyObject* NodeObj_getattro(NodeObj* self, PyObject* name) {
  PyObject* r = PyObject_GenericGetAttr(reinterpret_cast<PyObject*>(self), name);
  if (r || !PyErr_ExceptionMatches(PyExc_AttributeError)) return r;
  const char* s = PyUnicode_AsUTF8AndSize(name, nullptr);
  if (!s || s[0] == '_') return nullptr;  // keep Python's AttributeError
  PyErr_Clear();
  return NodeObj_getitem_impl(self, name, true);
}

int NodeObj_setattro(NodeObj* self, PyObject* name, PyObject* value) {
  const char* s = PyUnicode_AsUTF8AndSize(name, nullptr);
  if (!s) return -1;
  if (s[0] == '_') return PyObject_GenericSetAttr(reinterpret_cast<PyObject*>(self), name, value);
  return NodeObj_setitem_impl(self, name, value);
}

PyMethodDef NodeObj_methods[] = {
    {"get", (PyCFunction)(void (*)(void))NB_LOCKED(NodeObj_get), METH_VARARGS, "get(key): JS property"},
    {"set", (PyCFunction)(void (*)(void))NB_LOCKED(NodeObj_set), METH_VARARGS, "set(key, value): JS property"},
    {"call", (PyCFunction)(void (*)(void))NB_LOCKED(NodeObj_call_method), METH_VARARGS, "call(*args): call JS function"},
    {"wait", (PyCFunction)(void (*)(void))NB_LOCKED(NodeObj_wait), METH_NOARGS,
     "If this is a Promise, run the event loop until it settles and return its value"},
    {"to_python", (PyCFunction)(void (*)(void))NB_LOCKED(NodeObj_to_python), METH_NOARGS,
     "Deep-convert arrays/plain objects to list/dict"},
    {"keys", (PyCFunction)(void (*)(void))NB_LOCKED(NodeObj_keys), METH_NOARGS, "own enumerable property names"},
    {"release", (PyCFunction)(void (*)(void))NB_LOCKED(NodeObj_release), METH_NOARGS, "drop the V8 reference"},
    {nullptr, nullptr, 0, nullptr}};

PyGetSetDef NodeObj_getset[] = {
    {"js_typeof", (getter)(void (*)(void))NB_LOCKED(NodeObj_get_typeof), nullptr, "JavaScript typeof", nullptr},
    {nullptr, nullptr, nullptr, nullptr, nullptr}};

PyType_Slot NodeObj_slots[] = {
    {Py_tp_dealloc, (void*)NodeObj_dealloc},
    {Py_tp_traverse, (void*)NodeObj_traverse},
    {Py_tp_clear, (void*)NodeObj_clear},
    {Py_tp_methods, NodeObj_methods},
    {Py_tp_getset, NodeObj_getset},
    {Py_tp_repr, (void*)NB_LOCKED(NodeObj_repr)},
    {Py_tp_str, (void*)NB_LOCKED(NodeObj_str)},
    {Py_tp_call, (void*)NB_LOCKED(NodeObj_call)},
    {Py_tp_getattro, (void*)NB_LOCKED(NodeObj_getattro)},
    {Py_tp_setattro, (void*)NB_LOCKED(NodeObj_setattro)},
    {Py_mp_subscript, (void*)NB_LOCKED(NodeObj_subscript)},
    {Py_mp_ass_subscript, (void*)NB_LOCKED(NodeObj_setitem_impl)},
    {Py_tp_doc, (void*)"Proxy for a JavaScript object living in a NodeInterpreter."},
    {0, nullptr}};

PyType_Spec NodeObj_spec = {"nodebridge.NodeObject", 0 /* set in Module_exec */, 0,
                            Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC | Py_TPFLAGS_IMMUTABLETYPE |
                                Py_TPFLAGS_DISALLOW_INSTANTIATION,  // only created by the bridge
                            NodeObj_slots};

// ---------------------------------------------------------------------------
// module
// ---------------------------------------------------------------------------
// Backwards compatible helper: run code on a shared default interpreter and
// return a dict of its enumerable globals.
PyObject* mod_run_js(PyObject* module, PyObject* args) {
  const char* code;
  if (!PyArg_ParseTuple(args, "s:run_js", &code)) return nullptr;
  ModState* st = static_cast<ModState*>(PyModule_GetState(module));
  if (!st) return nullptr;
  if (!st->default_interp) {
    st->default_interp = PyObject_CallNoArgs(reinterpret_cast<PyObject*>(st->interp_type));
    if (!st->default_interp) return nullptr;
  }
  PyObject* r = PyObject_CallMethod(st->default_interp, "run", "s", code);
  if (!r) return nullptr;
  Py_DECREF(r);
  return PyObject_CallMethod(st->default_interp, "globals", nullptr);
}

PyObject* mod_node_version(PyObject*, PyObject*) {
  return PyUnicode_FromString(NODE_VERSION);
}

PyMethodDef module_methods[] = {
    {"run_js", NB_LOCKED(mod_run_js), METH_VARARGS,
     "run_js(code) -> dict: run on a shared default interpreter (legacy API)"},
    {"node_version", mod_node_version, METH_NOARGS, "Node.js version compiled against"},
    {nullptr, nullptr, 0, nullptr}};

int Module_exec(PyObject* m) {
  // Node.js is initialised once per process and its platform is process-global, so the
  // module can only live in the main interpreter.
  if (PyInterpreterState_GetID(PyInterpreterState_Get()) != 0) {
    PyErr_SetString(PyExc_ImportError, "nodebridge does not support sub-interpreters");
    return -1;
  }
  ModState* st = static_cast<ModState*>(PyModule_GetState(m));
  if (!st) return -1;
#if NB_USE_TYPE_DATA
  Interp_spec.basicsize = SpecBasicSize(sizeof(InterpData));
  NodeObj_spec.basicsize = SpecBasicSize(sizeof(NodeData));
#else
  Interp_spec.basicsize = SpecBasicSize(static_cast<InterpObj*>(nullptr));
  NodeObj_spec.basicsize = SpecBasicSize(static_cast<NodeObj*>(nullptr));
#endif
  st->interp_type = reinterpret_cast<PyTypeObject*>(PyType_FromModuleAndSpec(m, &Interp_spec, nullptr));
  st->nodeobj_type = reinterpret_cast<PyTypeObject*>(PyType_FromModuleAndSpec(m, &NodeObj_spec, nullptr));
  st->jserror = PyErr_NewExceptionWithDoc(
      "nodebridge.JSError",
      "A JavaScript exception. Attributes: js_name, js_message, js_stack, js_value.",
      PyExc_RuntimeError, nullptr);
  if (!st->interp_type || !st->nodeobj_type || !st->jserror ||
      PyModule_AddObjectRef(m, "NodeInterpreter", reinterpret_cast<PyObject*>(st->interp_type)) < 0 ||
      PyModule_AddObjectRef(m, "NodeObject", reinterpret_cast<PyObject*>(st->nodeobj_type)) < 0 ||
      PyModule_AddObjectRef(m, "JSError", st->jserror) < 0 ||
      PyModule_AddStringConstant(m, "NODE_VERSION", NODE_VERSION) < 0 ||
      PyModule_AddIntConstant(m, "_LIMITED_API", Py_LIMITED_API) < 0 ||
      PyModule_AddStringConstant(m, "_LAYOUT", NB_USE_TYPE_DATA ? "type-data" : "object-head") < 0) {
    return -1;  // state is released by m_clear/m_free when the half-built module dies
  }
  return 0;
}

int Module_traverse(PyObject* m, visitproc visit, void* arg) {
  ModState* st = static_cast<ModState*>(PyModule_GetState(m));
  if (st) {
    Py_VISIT(reinterpret_cast<PyObject*>(st->interp_type));
    Py_VISIT(reinterpret_cast<PyObject*>(st->nodeobj_type));
    Py_VISIT(st->jserror);
    Py_VISIT(st->default_interp);
  }
  return 0;
}

int Module_clear(PyObject* m) {
  ModState* st = static_cast<ModState*>(PyModule_GetState(m));
  if (st) {
    Py_CLEAR(st->default_interp);
    Py_CLEAR(st->jserror);
    Py_CLEAR(st->nodeobj_type);
    Py_CLEAR(st->interp_type);
  }
  return 0;
}

void Module_free(void* m) { Module_clear(static_cast<PyObject*>(m)); }

#if defined(Py_LIMITED_API) && Py_LIMITED_API + 0 >= 0x030F0000
// ---- Stable ABI 3.15+ (abi3t, PEP 803): PEP 793 export hook ------------------------
// PyModuleDef / PyModuleDef_Base are opaque under abi3t, so the module is described by a
// static PySlot array returned from PyModExport_nodebridge. Built for abi3 *and* abi3t at
// once (Py_LIMITED_API + Py_TARGET_ABI3T), the same binary loads on 3.15+ GIL and
// free-threaded interpreters.
PyABIInfo_VAR(abi_info);

#define NB_SLOT_PTR(id, ptr) {(id), PySlot_STATIC, {0}, {const_cast<void*>(static_cast<const void*>(ptr))}}
#define NB_SLOT_FUNC(id, fn) {(id), 0, {0}, {.sl_func = reinterpret_cast<_Py_funcptr_t>(fn)}}
#define NB_SLOT_SIZE(id, n) {(id), 0, {0}, {.sl_size = static_cast<Py_ssize_t>(n)}}
#define NB_SLOT_INTPTR(id, v) {(id), PySlot_INTPTR, {0}, {(void*)(v)}}

PySlot module_slots[] = {
    NB_SLOT_PTR(Py_mod_abi, &abi_info),
    NB_SLOT_PTR(Py_mod_name, "nodebridge"),
    NB_SLOT_PTR(Py_mod_doc, "Embed Node.js (libnode) in Python"),
    NB_SLOT_SIZE(Py_mod_state_size, sizeof(ModState)),
    NB_SLOT_PTR(Py_mod_methods, module_methods),
    NB_SLOT_FUNC(Py_mod_state_traverse, Module_traverse),
    NB_SLOT_FUNC(Py_mod_state_clear, Module_clear),
    NB_SLOT_FUNC(Py_mod_state_free, Module_free),
    NB_SLOT_FUNC(Py_mod_exec, Module_exec),
    // Node.js is process-global: main interpreter only.
    NB_SLOT_INTPTR(Py_mod_multiple_interpreters, Py_MOD_MULTIPLE_INTERPRETERS_NOT_SUPPORTED),
    // All entry points are serialised by g_bridge_mutex (see "Thread safety").
    NB_SLOT_INTPTR(Py_mod_gil, Py_MOD_GIL_NOT_USED),
    PySlot_END};

}  // namespace

PyMODEXPORT_FUNC PyModExport_nodebridge(void) {
  if (PyABIInfo_Check(&abi_info, "nodebridge") < 0) return nullptr;
  return module_slots;
}

#else
// ---- Stable ABI 3.10+ (abi3): PEP 489 multi-phase init via PyModuleDef -------------
PyModuleDef_Slot module_slots[] = {
    {Py_mod_exec, reinterpret_cast<void*>(Module_exec)},
#if defined(Py_LIMITED_API) && Py_LIMITED_API + 0 >= 0x030C0000
    {Py_mod_multiple_interpreters, Py_MOD_MULTIPLE_INTERPRETERS_NOT_SUPPORTED},
#endif
#if defined(Py_LIMITED_API) && Py_LIMITED_API + 0 >= 0x030D0000
    {Py_mod_gil, Py_MOD_GIL_NOT_USED},
#endif
    {0, nullptr}};

PyModuleDef module_def = {PyModuleDef_HEAD_INIT,
                          "nodebridge",
                          "Embed Node.js (libnode) in Python",
                          static_cast<Py_ssize_t>(sizeof(ModState)),
                          module_methods,
                          module_slots,
                          Module_traverse,
                          Module_clear,
                          Module_free};

}  // namespace

PyMODINIT_FUNC PyInit_nodebridge(void) { return PyModuleDef_Init(&module_def); }
#endif
