// nodebridge.cc -- Python extension module: run Node.js from Python.
//
//   import nodebridge
//   a = nodebridge.NodeInterpreter()          # own isolate/context/event loop
//   a.run("var x = 1")                         # same namespace for every run()
//   a.run("import fs from 'node:fs'; x + 1")  # static import / top-level await
//   b = nodebridge.NodeInterpreter()          # fully isolated from `a`
//
// Every NodeInterpreter is one Node.js "thread" (isolate + environment + event loop) with its
// own lock, so different interpreters run in parallel; see "Concurrency model" below.
#define PY_SSIZE_T_CLEAN
// Full CPython API (not the Stable ABI). Node/V8 have no stable ABI either, and
// the full API is required for free-threaded 3.13t/3.14t and for the fastest
// accessors (direct struct fields, vectorcall, sequence macros).
#include <Python.h>
#include <cstddef>

// pyconfig.h (Windows) defines COMPILER, which collides with v8::StateTag::COMPILER.
#ifdef COMPILER
#undef COMPILER
#endif

#include "nodewrapper.h"
#include "nodebridge_owner.h"

#include <node_buffer.h>

#include <cmath>
#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <memory>
#include <mutex>
#include <new>
#include <optional>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

using nodebridge::NodeInstance;
using nodebridge::Outcome;
using v8::Local;
using v8::Value;

namespace {

// Sequence item as a new reference. Lists use PyList_GetItemRef on 3.13+
// (borrowed PyList_GetItem is not free-thread-safe). Tuples are immutable, so
// PyTuple_GET_ITEM + NewRef is sufficient (PyTuple_GetItemRef is not in all 3.13/3.14 headers).
inline PyObject* SeqItemRef(PyObject* seq, Py_ssize_t i) {
  if (PyList_Check(seq)) {
#if PY_VERSION_HEX >= 0x030D0000
    return PyList_GetItemRef(seq, i);
#else
    return Py_XNewRef(PyList_GET_ITEM(seq, i));
#endif
  }
  if (PyTuple_Check(seq))
    return Py_XNewRef(PyTuple_GET_ITEM(seq, i));
  return PySequence_GetItem(seq, i);
}

// ---------------------------------------------------------------------------
// Instance layout: ordinary heap-type structs with PyObject_HEAD and a payload
// reached as `&obj->data`. Types are created with PyType_FromModuleAndSpec
// (multi-phase init + module state); they are immutable and not subclassable.
// ---------------------------------------------------------------------------
struct InterpObj;
struct NodeObj;
struct Core;

struct InterpData {
  std::shared_ptr<Core>* core;     // owned; the Node.js side (see "Concurrency model")
};

struct NodeData {
  InterpObj* interp;               // strong reference
  v8::Global<Value>* value;
  v8::Global<Value>* holder;       // `this` to use when called (may be null)
};

struct InterpObj {
  PyObject_HEAD
  InterpData data;
};
struct NodeObj {
  PyObject_HEAD
  NodeData data;
};

inline PyObject* TypeAlloc(PyTypeObject* type) { return type->tp_alloc(type, 0); }
inline void TypeFree(PyTypeObject* type, void* self) { type->tp_free(self); }

inline PyObject* Obj(InterpObj* o) { return reinterpret_cast<PyObject*>(o); }
inline PyObject* Obj(NodeObj* o) { return reinterpret_cast<PyObject*>(o); }
inline InterpData* D(InterpObj* o) { return &o->data; }
inline NodeData* D(NodeObj* o) { return &o->data; }

// ---------------------------------------------------------------------------
// Concurrency model (the one Node.js uses for worker_threads)
//
// Node.js gives every worker thread its own v8::Isolate, node::Environment and uv loop
// (node_worker.cc: NewIsolate + RegisterIsolate, CreateEnvironment, SpinEventLoop); the
// thread holds a v8::Locker for its isolate while it runs it. The only process-wide pieces
// are per-process initialisation and the node::MultiIsolatePlatform, which is thread-safe
// and keeps per-isolate task queues. Threads never touch another isolate's handles; they
// talk through thread-safe channels (uv_async_t / MessagePort) and node::Stop().
//
// nodebridge maps that 1:1 onto NodeInterpreter (each one is a CommonEnvironmentSetup, the
// embedder API wrapping exactly those steps):
//   * every NodeInterpreter owns a Core: its NodeInstance, its live NodeObjects and a
//     recursive per-isolate lock (Core::mu). Each Python-facing entry point takes the lock
//     of the interpreter it works on -- only that one, so there is no lock ordering. Calls
//     on different interpreters run in parallel on different Python threads; calls on the
//     same interpreter are serialised (an isolate is single-threaded, just like one Node.js
//     thread). v8::Locker inside it is then uncontended; recursion covers JS -> Python ->
//     nodebridge re-entry on the same thread.
//   * the lock is never waited for while attached to Python: try_lock, else detach
//     (PyEval_SaveThread), block, re-attach -- so a waiting thread never holds the GIL (GIL
//     builds) or stalls a stop-the-world pause (free-threaded builds).
//   * long-running JavaScript (run(), calls, awaiting promises, spin_event_loop(), the exit
//     drain, creating/disposing an environment) runs detached from Python as well
//     (nodebridge::SetHostThreadHooks): nodewrapper never calls into Python, and nothing on
//     our stack holds borrowed Python state across it. This is what makes JS on two
//     interpreters actually overlap on GIL builds too.
//   * V8 handles never leave their isolate: NodeObjects remember their interpreter, are only
//     unwrapped under its lock, and passing one to another interpreter raises ValueError.
//   * tp_dealloc / tp_clear (they run inside the cyclic GC) never block on the isolate lock:
//     they try it and otherwise queue the handles on the Core (Core::pending), which the next
//     lock holder releases. NodeInterpreter's tp_dealloc, which closes the environment, then
//     waits for the environment's in-flight work (event loop drain, pybridge callAsync on
//     threadpool threads) detached from Python, like shutdown() and the atexit hook do.
//   * state of one Python (sub)interpreter lives in the module state: heap types, JSError
//     and the registry of open interpreters used by shutdown()/atexit. There is no static
//     PyObject*, so the module supports subinterpreters with their own GIL.
// ---------------------------------------------------------------------------

// Open NodeInterpreters of one module object (= one Python interpreter), for shutdown(), and
// the interpreter's side of the JS -> Python callback protocol (nodebridge_owner.h).
struct Registry {
  std::mutex mu;
  std::unordered_map<Core*, std::weak_ptr<Core>> live;

  // In-flight JS -> Python callbacks (pybridge attach()..detach()) and the closed flag, both
  // guarded by cb_mu. CloseCallbacks() (atexit hook / module free) sets `closed`, then waits
  // -- detached -- until `inflight` drops to the waiting thread's own callbacks; attach()
  // checks `closed` and increments `inflight` atomically, so no callback can attach to this
  // interpreter once it starts tearing down, and none is still attached when it does.
  std::mutex cb_mu;
  std::condition_variable cb_cv;
  long inflight = 0;
  bool closed = false;
  std::atomic<bool> py_closed{false};  // == closed, for lock-free reads

  // Close hooks (pybridge: release the Python objects it holds), run once by CloseCallbacks.
  std::recursive_mutex hooks_mu;
  std::vector<std::pair<nodebridge_close_hook_fn, void*>> hooks;
};

// Owner record of one Node.js environment (C ABI in include/nodebridge_owner.h), published on
// the environment's global object for the pybridge addon. Besides the owning interpreter it
// tracks which thread currently runs the environment and with which thread state, so a
// callback from JS on that thread re-attaches exactly that thread state. Heap-allocated and
// reference counted: the Core holds one reference, pybridge one per environment that uses it
// (nodebridge_owner_acquire), so a record outlives its Core while pybridge still uses it.
struct Owner : nodebridge_owner {
  std::atomic<long> refs{1};
  std::shared_ptr<Registry> registry;           // owning interpreter's registry
  std::atomic<unsigned long> thread{0};         // thread running the environment (0: none)
  std::atomic<PyThreadState*> tstate{nullptr};  // its thread state
  std::atomic<bool> detached{false};            // ... currently detached (JS is running)
#if PY_VERSION_HEX >= 0x030F0000
  PyInterpreterView* view = nullptr;            // PEP 788, for attaching from other threads
#endif
};

// Process-wide set of live owner records (by address): nodebridge_owner_acquire() only hands
// out records found here, so a forged or stale BigInt is never dereferenced. Leaked on
// purpose (used until process exit, from any interpreter).
std::mutex g_owners_mu;
std::unordered_map<uintptr_t, Owner*>* g_owners = new std::unordered_map<uintptr_t, Owner*>();

void OwnerRelease(Owner* o) {
  if (!o || o->refs.fetch_sub(1) != 1) return;
#if PY_VERSION_HEX >= 0x030F0000
  if (o->view) PyInterpreterView_Close(o->view);  // needs no thread state (PEP 788)
#endif
  delete o;  // no Python API: may run on any thread, attached or not
}

void PublishOwner(Owner* o) {
  std::lock_guard<std::mutex> lock(g_owners_mu);
  g_owners->emplace(reinterpret_cast<uintptr_t>(o), o);
}

// Before the Core's reference is dropped: from here on acquire() no longer finds the record.
void UnpublishOwner(Owner* o) {
  std::lock_guard<std::mutex> lock(g_owners_mu);
  g_owners->erase(reinterpret_cast<uintptr_t>(o));
}

struct Core {
  std::recursive_mutex mu;     // the per-isolate lock (see above)
  int depth = 0;               // nesting of IsolateGuard on the owning thread (guarded by mu)
  std::mutex side;             // objects / pending; only held for a few pointer operations
  NodeInstance* inst = nullptr;                // null once closed
  std::unordered_set<NodeObj*> objects;        // live NodeObjects (guarded by side)
  std::vector<v8::Global<Value>*> pending;     // handles queued by a busy dealloc (side)
  std::string base_dir;
  int exit_code = 0;           // set by the shutdown drain (valid when has_exit_code)
  bool has_exit_code = false;
  bool timed_out = false;      // the exit drain hit NODEBRIDGE_EXIT_TIMEOUT / timeout=
  std::shared_ptr<Registry> registry;
  Owner* owner = nullptr;      // published to pybridge (see nodebridge_owner.h); one reference
  ~Core();
};

inline Core* C(InterpObj* o) { return o->data.core ? o->data.core->get() : nullptr; }
inline Core* CoreOf(InterpObj* o) { return C(o); }
inline Core* CoreOf(NodeObj* o) { return o->data.interp ? C(o->data.interp) : nullptr; }
inline Core* CoreOf(PyObject* o) { return CoreOf(reinterpret_cast<NodeObj*>(o)); }  // NodeObject vectorcall

// Per-module state (PEP 489 multi-phase init + PEP 573): the heap types, the exception
// class and the registry of open interpreters live here, reachable from any instance via
// PyType_GetModuleState(Py_TYPE(obj)) -- no process-global PyObject pointers.
struct ModState {
  PyTypeObject* interp_type;
  PyTypeObject* nodeobj_type;
  PyObject* jserror;
  std::shared_ptr<Registry>* registry;  // owned, freed in m_free
};

inline ModState* State(PyObject* obj) {
  return static_cast<ModState*>(PyType_GetModuleState(Py_TYPE(obj)));
}
inline ModState* State(InterpObj* o) { return State(reinterpret_cast<PyObject*>(o)); }

void DrainPending(Core* c);  // defined after the payload accessors

// ---------------------------------------------------------------------------
// Owner record: thread bookkeeping and the attach protocol for JS -> Python callbacks
// ---------------------------------------------------------------------------
PyThreadState* UncheckedTstate() {
#if PY_VERSION_HEX >= 0x030D0000
  return PyThreadState_GetUnchecked();
#else
  return _PyThreadState_UncheckedGet();
#endif
}

// The current (attached) thread runs this environment for the scope's lifetime. Nests
// (JS -> Python -> nodebridge re-entry on one thread); restores the previous record.
class OwnerScope {
 public:
  explicit OwnerScope(Owner* o) : o_(o) {
    if (!o_) return;
    thread_ = o_->thread.load();
    tstate_ = o_->tstate.load();
    detached_ = o_->detached.load();
    o_->tstate.store(PyThreadState_Get());
    o_->detached.store(false);
    o_->thread.store(PyThread_get_thread_ident());
  }
  ~OwnerScope() {
    if (!o_) return;
    o_->thread.store(thread_);
    o_->tstate.store(tstate_);
    o_->detached.store(detached_);
  }
  OwnerScope(const OwnerScope&) = delete;
  OwnerScope& operator=(const OwnerScope&) = delete;

 private:
  Owner* o_;
  unsigned long thread_ = 0;
  PyThreadState* tstate_ = nullptr;
  bool detached_ = false;
};

// nodewrapper's host hooks (SetHostThreadHooks): detach from / re-attach to Python around
// long-running JS. Only the thread that runs the environment (per the owner record) and only
// if it is attached; otherwise a no-op (nullptr token). pybridge may re-attach and re-detach
// the same thread state in between (OwnerAttach / OwnerDetach).
void* LeavePython(void* ctx) {
  Owner* o = static_cast<Owner*>(ctx);
  if (!o || o->detached.load() || o->thread.load() != PyThread_get_thread_ident()) return nullptr;
  PyThreadState* ts = PyEval_SaveThread();
  o->tstate.store(ts);
  o->detached.store(true);
  return ts;
}

void EnterPython(void* ctx, void* token) {
  if (!token) return;
  Owner* o = static_cast<Owner*>(ctx);
  PyEval_RestoreThread(o->tstate.load());
  o->detached.store(false);
}

int OwnerClosed(nodebridge_owner* self) {
  Owner* o = static_cast<Owner*>(self);
  return o->registry->py_closed.load() ? 1 : 0;
}

// Lock `m` without ever blocking while attached to Python (detach while waiting), so a waiter
// can never hold a GIL another thread needs or stall a free-threaded stop-the-world pause.
template <class M>
void LockDetached(M& m) {
  if (m.try_lock()) return;
  if (UncheckedTstate()) {
    PyThreadState* ts = PyEval_SaveThread();
    m.lock();
    PyEval_RestoreThread(ts);
  } else {
    m.lock();
  }
}

// This thread's in-flight callbacks per registry: CloseCallbacks() never waits for callbacks
// of the waiting thread itself (it could be inside one).
thread_local std::vector<std::pair<const Registry*, long>> t_callbacks;

long& ThreadCallbacks(const Registry* r) {
  for (auto& e : t_callbacks)
    if (e.first == r) return e.second;
  t_callbacks.emplace_back(r, 0);
  return t_callbacks.back().second;
}

// Start of a callback: fails once the interpreter is closed. No Python API.
bool BeginCallback(Registry* r) {
  {
    std::lock_guard<std::mutex> lock(r->cb_mu);
    if (r->closed) return false;
    ++r->inflight;
  }
  ++ThreadCallbacks(r);
  return true;
}

// End of a callback, after the thread has left Python. No Python API.
void EndCallback(Registry* r) {
  --ThreadCallbacks(r);
  {
    std::lock_guard<std::mutex> lock(r->cb_mu);
    --r->inflight;
  }
  r->cb_cv.notify_all();
}

constexpr uintptr_t kTokNoop = 1;      // already attached with the right thread state
constexpr uintptr_t kTokRestored = 2;  // re-attached the environment thread's own state

struct ForeignAttach {                 // attach from a thread that does not run the env
#if PY_VERSION_HEX >= 0x030F0000
  PyThreadStateToken* token = nullptr; // PEP 788
#endif
  PyThreadState* prev = nullptr;       // thread state this thread had attached before
  PyThreadState* mine = nullptr;       // temporary thread state of the owning interpreter
};

int OwnerAttach(nodebridge_owner* self, void** token) {
  Owner* o = static_cast<Owner*>(self);
  Registry* r = o->registry.get();
  // Counted before attaching: CloseCallbacks() either sees this callback (and waits for it)
  // or the callback sees `closed` (and never attaches).
  if (!BeginCallback(r)) return -1;
  if (o->thread.load() == PyThread_get_thread_ident()) {
    // Same thread as the running environment: its thread state is the right one.
    if (o->detached.load()) {
      PyEval_RestoreThread(o->tstate.load());
      o->detached.store(false);
      *token = reinterpret_cast<void*>(kTokRestored);
    } else {
      *token = reinterpret_cast<void*>(kTokNoop);
    }
    return 0;
  }
  PyInterpreterState* interp = static_cast<PyInterpreterState*>(o->interp);
  PyThreadState* cur = UncheckedTstate();
  if (cur && PyThreadState_GetInterpreter(cur) == interp) {
    *token = reinterpret_cast<void*>(kTokNoop);
    return 0;
  }
  ForeignAttach* fa = new (std::nothrow) ForeignAttach();
  if (!fa) {
    EndCallback(r);
    return -1;
  }
#if PY_VERSION_HEX >= 0x030F0000
  if (o->view) {
    // Kept on 3.15+ as a second line of defence: fails (NULL) instead of hanging if the
    // interpreter is finalizing; restores the previously attached thread state on release.
    fa->token = PyThreadState_EnsureFromView(o->view);
    if (!fa->token) {
      delete fa;
      EndCallback(r);
      return -1;
    }
    *token = fa;
    return 0;
  }
#endif
  // Not closed and counted: the interpreter cannot start tearing down before EndCallback.
  if (cur) fa->prev = PyEval_SaveThread();
  fa->mine = PyThreadState_New(interp);
  if (!fa->mine) {
    if (fa->prev) PyEval_RestoreThread(fa->prev);
    delete fa;
    EndCallback(r);
    return -1;
  }
  PyEval_RestoreThread(fa->mine);
  *token = fa;
  return 0;
}

void OwnerDetach(nodebridge_owner* self, void* token) {
  Owner* o = static_cast<Owner*>(self);
  Registry* r = o->registry.get();
  uintptr_t t = reinterpret_cast<uintptr_t>(token);
  if (!token) return;
  if (t == kTokNoop) {
    // nothing to undo
  } else if (t == kTokRestored) {
    o->tstate.store(PyEval_SaveThread());
    o->detached.store(true);
  } else {
    ForeignAttach* fa = static_cast<ForeignAttach*>(token);
#if PY_VERSION_HEX >= 0x030F0000
    if (fa->token) {
      PyThreadState_Release(fa->token);
    } else
#endif
    {
      PyThreadState_Clear(fa->mine);
      PyThreadState_DeleteCurrent();
      if (fa->prev) PyEval_RestoreThread(fa->prev);
    }
    delete fa;
  }
  EndCallback(r);
}

int OwnerAddCloseHook(nodebridge_owner* self, nodebridge_close_hook_fn fn, void* data) {
  Registry* r = static_cast<Owner*>(self)->registry.get();
  LockDetached(r->hooks_mu);
  std::lock_guard<std::recursive_mutex> lock(r->hooks_mu, std::adopt_lock);
  // `closed` is set before the hooks are taken (CloseCallbacks): a hook added while it is
  // not set yet is guaranteed to run.
  if (r->py_closed.load()) return -1;
  r->hooks.emplace_back(fn, data);
  return 0;
}

int OwnerRemoveCloseHook(nodebridge_owner* self, nodebridge_close_hook_fn fn, void* data) {
  Registry* r = static_cast<Owner*>(self)->registry.get();
  LockDetached(r->hooks_mu);  // waits (detached) while the hooks run
  std::lock_guard<std::recursive_mutex> lock(r->hooks_mu, std::adopt_lock);
  for (auto it = r->hooks.begin(); it != r->hooks.end(); ++it) {
    if (it->first == fn && it->second == data) {
      r->hooks.erase(it);
      return 1;
    }
  }
  return 0;
}

// The interpreter is going away (atexit hook, module free; attached, interpreter still
// alive). 1) closed: no callback can attach any more; 2) wait, detached, until every other
// thread's in-flight callback has left Python; 3) run the close hooks attached, so pybridge
// releases its Python objects while the interpreter can still run their finalizers.
// Idempotent.
void CloseCallbacks(Registry* r) {
  long mine = ThreadCallbacks(r);
  bool wait;
  {
    std::lock_guard<std::mutex> lock(r->cb_mu);
    r->closed = true;
    r->py_closed.store(true);
    wait = r->inflight > mine;
  }
  if (wait) {
    Py_BEGIN_ALLOW_THREADS
    std::unique_lock<std::mutex> lock(r->cb_mu);
    r->cb_cv.wait(lock, [&] { return r->inflight <= mine; });
    Py_END_ALLOW_THREADS
  }
  LockDetached(r->hooks_mu);
  std::lock_guard<std::recursive_mutex> lock(r->hooks_mu, std::adopt_lock);
  while (!r->hooks.empty()) {  // a hook may add (refused) or remove hooks: pop one at a time
    std::pair<nodebridge_close_hook_fn, void*> h = r->hooks.back();
    r->hooks.pop_back();
    h.first(h.second);
  }
}

// Holds one interpreter's isolate lock on the current thread (and records the thread as the
// one running the environment, see OwnerScope).
class IsolateGuard {
 public:
  explicit IsolateGuard(Core* c) : c_(c) {
    if (!c_->mu.try_lock()) {
      PyThreadState* ts = PyEval_SaveThread();
      c_->mu.lock();
      PyEval_RestoreThread(ts);
    }
    bind_.emplace(c_->owner);
    if (c_->depth++ == 0) DrainPending(c_);
  }
  ~IsolateGuard() {
    if (--c_->depth == 0) DrainPending(c_);
    bind_.reset();
    c_->mu.unlock();
  }
  IsolateGuard(const IsolateGuard&) = delete;
  IsolateGuard& operator=(const IsolateGuard&) = delete;

 private:
  Core* c_;
  std::optional<OwnerScope> bind_;
};

// Locked<f>::Call has f's exact signature and runs f under the isolate lock of the
// interpreter its first argument (NodeInterpreter or NodeObject) belongs to; used in the
// slot / method / getset tables so no entry point can forget the lock. A NodeObject without
// an interpreter (released) runs unlocked and f reports the error.
template <auto F> struct Locked;
template <typename R, typename Self, typename... A, R (*F)(Self*, A...)>
struct Locked<F> {
  static R Call(Self* self, A... a) {
    Core* c = CoreOf(self);
    if (!c) return F(self, a...);
    IsolateGuard guard(c);
    return F(self, a...);
  }
};
#define NB_LOCKED(f) (&Locked<f>::Call)

constexpr int kMaxDepth = 64;

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------
bool CheckOpen(InterpObj* self) {
  if (C(self)->inst == nullptr || C(self)->inst->isolate() == nullptr) {
    PyErr_SetString(PyExc_RuntimeError, "NodeInterpreter is closed");
    return false;
  }
  if (!C(self)->inst->alive()) {
    PyErr_Format(PyExc_RuntimeError,
                 "NodeInterpreter has stopped (process.exit(%d) was called)",
                 C(self)->inst->exit_code());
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
  NodeInstance* inst = C(self)->inst;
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
  v8::Isolate* iso = C(self)->inst->isolate();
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
    std::lock_guard<std::mutex> side(C(self)->side);
    C(self)->objects.insert(o);
  }
  return reinterpret_cast<PyObject*>(o);
}

PyObject* ToPython(InterpObj* self, Local<Value> v, int depth) {
  NodeInstance* inst = C(self)->inst;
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
      PyList_SET_ITEM(list, i, item);  // steals `item`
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
  NodeInstance* inst = C(self)->inst;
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
    Py_ssize_t n = PySequence_Fast_GET_SIZE(seq);
    Local<v8::Array> arr = v8::Array::New(iso, static_cast<int>(n));
    for (Py_ssize_t i = 0; i < n; ++i) {
      PyObject* py_item = SeqItemRef(seq, i);
      if (!py_item) { Py_DECREF(seq); return false; }
      Local<Value> item;
      bool ok = ToJS(self, py_item, &item, depth + 1);
      Py_DECREF(py_item);
      if (!ok || arr->Set(ctx, static_cast<uint32_t>(i), item).IsNothing()) {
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
    // Snapshot first so we never walk a live dict with borrowed PyDict_Next refs
    // (unsafe if another thread mutates it on a free-threaded build).
    PyObject* items = PyDict_Items(o);
    if (!items) return false;
    Local<v8::Object> obj = v8::Object::New(iso);
    Py_ssize_t n = PyList_GET_SIZE(items);
    for (Py_ssize_t i = 0; i < n; ++i) {
      PyObject* pair = PyList_GET_ITEM(items, i);  // we own `items`
      PyObject* k = PyTuple_GET_ITEM(pair, 0);
      PyObject* val = PyTuple_GET_ITEM(pair, 1);
      PyObject* ks = PyObject_Str(k);
      if (!ks) { Py_DECREF(items); return false; }
      Local<Value> jv;
      bool ok = ToJS(self, val, &jv, depth + 1);
      if (ok) ok = obj->Set(ctx, inst->Str(PyUnicode_AsUTF8AndSize(ks, nullptr)), jv).IsJust();
      Py_DECREF(ks);
      if (!ok) {
        Py_DECREF(items);
        if (!PyErr_Occurred()) PyErr_SetString(PyExc_RuntimeError, "object conversion failed");
        return false;
      }
    }
    Py_DECREF(items);
    *out = obj;
    return true;
  }
  const char* tname = Py_TYPE(o) && Py_TYPE(o)->tp_name ? Py_TYPE(o)->tp_name : "<unknown>";
  PyErr_Format(PyExc_TypeError, "cannot convert Python object of type '%s' to JavaScript", tname);
  return false;
}

bool KeyToJS(InterpObj* self, PyObject* key, Local<Value>* out) {
  if (PyLong_Check(key) && !PyBool_Check(key)) {
    long long i = PyLong_AsLongLong(key);
    if (i == -1 && PyErr_Occurred()) return false;
    *out = v8::Number::New(C(self)->inst->isolate(), static_cast<double>(i));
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
// Isolate lock held. Releases handles queued by a dealloc that found the lock busy.
void DrainPending(Core* c) {
  std::vector<v8::Global<Value>*> work;
  {
    std::lock_guard<std::mutex> side(c->side);
    if (c->pending.empty()) return;
    work.swap(c->pending);
  }
  if (c->inst && c->inst->isolate()) {
    NodeInstance::Scope scope(c->inst);
    for (v8::Global<Value>* g : work) {
      g->Reset();
      delete g;
    }
  }
  // else: CoreRelease empties the queue before disposing the isolate, so nothing can be left;
  // never touch (or ~Global) a handle of a disposed isolate.
}

void Unregister(Core* c) {
  if (!c->registry) return;
  std::lock_guard<std::mutex> lock(c->registry->mu);
  c->registry->live.erase(c);
}

// May tp_dealloc / ~Core detach from Python while they tear an environment down? Yes, except
// while the runtime is finalizing (the finalizing thread is the only one allowed to run, and
// pybridge callbacks already fail by then, see Registry::py_closed).
inline bool CanDetachInDealloc() { return !Py_IsFinalizing(); }

// Shut an interpreter down (isolate lock held). The Node.js environment first runs node.exe's
// exit sequence (event loop to completion, 'beforeExit', 'exit'; bounded by `timeout`, see
// NODEBRIDGE_EXIT_TIMEOUT), then its V8 handles are released and the environment is disposed.
// With release_gil the thread is detached from Python while the loop spins and while the
// environment is disposed. Every caller passes it (shutdown(), close(), atexit, tp_dealloc,
// ~Core): in-flight work of the environment -- a pybridge callAsync on a libuv threadpool
// thread, a JS callback into Python -- needs Python, and the loop only finishes once that work
// has. Waiting for it while still attached would deadlock on GIL builds (and stall
// stop-the-world on free-threaded ones). Nothing Python is touched while detached: the hooks
// only run around nodewrapper's drain and FreeEnvironment, and a pybridge callback re-attaches
// through the owner record.
void CoreRelease(Core* c, double timeout = -1, bool release_gil = false) {
  NodeInstance* inst = c->inst;
  if (!inst) return;
  if (inst->draining()) {  // close() called from a JS callback during the drain
    inst->RequestStop();
    return;
  }
  DrainPending(c);  // queued handles belong to this isolate
  if (inst->isolate() != nullptr) {
    nodebridge::ShutdownOptions opt;
    opt.timeout = timeout;
    if (release_gil) {
      Owner* o = c->owner;
      opt.release_gil = [o]() -> void* { return LeavePython(o); };
      opt.acquire_gil = [o](void* tok) { EnterPython(o, tok); };
    }
    const nodebridge::ShutdownInfo& info = inst->Drain(opt);
    c->exit_code = info.exit_code;
    c->has_exit_code = true;
    c->timed_out = info.timed_out;
  }
  if (inst->isolate() != nullptr) {
    NodeInstance::Scope scope(inst);
    std::lock_guard<std::mutex> side(c->side);
    for (NodeObj* o : c->objects) {
      if (D(o)->value) { D(o)->value->Reset(); delete D(o)->value; D(o)->value = nullptr; }
      if (D(o)->holder) { D(o)->holder->Reset(); delete D(o)->holder; D(o)->holder = nullptr; }
    }
    // Handles queued during the drain. From here on nothing new can be queued: every
    // NodeObject's handles are gone, and they are only read under `side`.
    for (v8::Global<Value>* g : c->pending) {
      g->Reset();
      delete g;
    }
    c->pending.clear();
  }
  Unregister(c);
  c->inst = nullptr;
  // NodeInstance::Close(): FreeEnvironment (cleanup hooks -- pybridge may attach through the
  // owner record), dispose isolate + loop.
  void* tok = release_gil ? LeavePython(c->owner) : nullptr;
  delete inst;
  EnterPython(c->owner, tok);
  // The environment is gone: its record can no longer be acquired by pybridge (environments
  // that hold a reference keep using it; ~Core drops the Core's reference).
  if (c->owner) UnpublishOwner(c->owner);
}

// Runs when the last owner lets go. Normally the NodeInterpreter's tp_dealloc already closed
// the environment; if shutdown() on another thread held the lock at that moment, that thread
// closes it and is the last owner. Nobody can hold the lock here.
Core::~Core() {
  if (inst) {
    std::lock_guard<std::recursive_mutex> lock(mu);
    OwnerScope bind(owner);
    ++depth;
    CoreRelease(this, -1, CanDetachInDealloc());
    --depth;
  }
  Unregister(this);
  if (owner) {
    UnpublishOwner(owner);  // pybridge can no longer acquire it ...
    OwnerRelease(owner);    // ... and the record lives on while pybridge holds references
    owner = nullptr;
  }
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
    for (Py_ssize_t i = 0, n = PySequence_Fast_GET_SIZE(seq); i < n; ++i) {
      PyObject* it = SeqItemRef(seq, i);
      if (!it) { Py_DECREF(seq); return false; }
      const char* s = PyUnicode_Check(it) ? PyUnicode_AsUTF8AndSize(it, nullptr) : nullptr;
      if (!s) {
        Py_DECREF(it);
        Py_DECREF(seq);
        if (!PyErr_Occurred()) PyErr_SetString(PyExc_TypeError, "argv items must be str");
        return false;
      }
      out->push_back(s);
      Py_DECREF(it);
    }
    Py_DECREF(seq);
    return true;
  };
  std::vector<std::string> a, ea;
  if (!to_list(argv, &a) || !to_list(exec_argv, &ea)) return nullptr;

  ModState* st = static_cast<ModState*>(PyType_GetModuleState(type));
  if (!st || !st->registry) {
    PyErr_SetString(PyExc_RuntimeError, "nodebridge module state is not available");
    return nullptr;
  }
  std::string error;
  std::unique_ptr<NodeInstance> inst;
  // Creating an isolate + environment takes a while and touches no Python state: let other
  // threads run (and create their own interpreters in parallel).
  Py_BEGIN_ALLOW_THREADS
  inst = NodeInstance::Create(base, a, ea, &error);
  Py_END_ALLOW_THREADS
  if (!inst) {
    PyErr_SetString(PyExc_RuntimeError, error.c_str());
    return nullptr;
  }
  std::shared_ptr<Core> core = std::make_shared<Core>();
  core->inst = inst.release();
  core->base_dir = base;
  core->registry = *st->registry;
  // Record the owning Python interpreter on the environment for JS -> Python callbacks.
  Owner* owner = new (std::nothrow) Owner();
  if (!owner) {
    PyErr_NoMemory();
    return nullptr;  // ~Core disposes the environment
  }
  owner->magic = NODEBRIDGE_OWNER_MAGIC;
  owner->version = NODEBRIDGE_OWNER_VERSION;
  owner->interp = PyInterpreterState_Get();
  owner->attach = OwnerAttach;
  owner->detach = OwnerDetach;
  owner->closed = OwnerClosed;
  owner->add_close_hook = OwnerAddCloseHook;
  owner->remove_close_hook = OwnerRemoveCloseHook;
  owner->registry = core->registry;
#if PY_VERSION_HEX >= 0x030F0000
  owner->view = PyInterpreterView_FromCurrent();
  if (!owner->view) PyErr_Clear();  // fall back to PyThreadState_New for other threads
#endif
  core->owner = owner;
  PublishOwner(owner);
  core->inst->set_host_context(owner);
  if (!core->inst->DefineHiddenPointer(NODEBRIDGE_OWNER_SYMBOL,
                                        static_cast<nodebridge_owner*>(owner))) {
    PyErr_SetString(PyExc_RuntimeError, "cannot publish the nodebridge owner record");
    return nullptr;  // ~Core disposes the environment
  }
  InterpObj* self = reinterpret_cast<InterpObj*>(TypeAlloc(type));
  if (!self) return nullptr;  // ~Core disposes the environment
  D(self)->core = new std::shared_ptr<Core>(core);
  {
    std::lock_guard<std::mutex> lock(core->registry->mu);
    core->registry->live.emplace(core.get(), core);
  }
  return reinterpret_cast<PyObject*>(self);
}

// Not wrapped in NB_LOCKED (see "Concurrency model"): never blocks.
void Interp_dealloc(InterpObj* self) {
  PyObject_GC_UnTrack(self);
  std::shared_ptr<Core>* sp = D(self)->core;
  D(self)->core = nullptr;
  if (sp) {
    Core* c = sp->get();
    if (c->mu.try_lock()) {
      {
        // The object is already untracked and unreachable (no resurrection possible; nothing
        // below touches it). Detaching in tp_dealloc is as legitimate as in any finalizer: the
        // GIL may switch threads inside a dealloc anyway, GC state is protected by its own
        // `collecting` flag, free-threaded builds suspend critical sections on detach, and
        // the thread state (hence a pending exception, the trashcan depth) is restored as is.
        OwnerScope bind(c->owner);
        ++c->depth;
        CoreRelease(c, -1, CanDetachInDealloc());
        --c->depth;
      }
      c->mu.unlock();
    }  // else nodebridge.shutdown() on another thread holds it and closes it
    delete sp;  // the last owner runs ~Core
  }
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
  NodeInstance::Scope scope(C(self)->inst);
  Outcome out = C(self)->inst->Run(std::string(code, code_len), filename ? filename : "",
                                await_result != 0);
  if (!out.ok()) return RaiseOutcome(self, out);
  return WrapValue(self, out.value, Local<Value>());
}

PyObject* Interp_get(InterpObj* self, PyObject* args) {
  const char* name;
  PyObject* dflt = nullptr;
  if (!PyArg_ParseTuple(args, "s|O:get", &name, &dflt)) return nullptr;
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(C(self)->inst);
  Outcome out = C(self)->inst->CallHelper("lookup", {C(self)->inst->Str(name)});
  if (!out.ok()) return RaiseOutcome(self, out);
  Local<v8::Object> r = out.value.As<v8::Object>();
  Local<Value> found, value;
  Local<v8::Context> ctx = scope.context();
  if (!r->Get(ctx, C(self)->inst->Str("found")).ToLocal(&found) || !found->IsTrue()) {
    if (dflt) { Py_INCREF(dflt); return dflt; }
    PyErr_Format(PyExc_KeyError, "'%s' is not defined in this NodeInterpreter", name);
    return nullptr;
  }
  if (!r->Get(ctx, C(self)->inst->Str("value")).ToLocal(&value)) Py_RETURN_NONE;
  return WrapValue(self, value, C(self)->inst->global());
}

PyObject* Interp_set(InterpObj* self, PyObject* args) {
  const char* name;
  PyObject* value;
  if (!PyArg_ParseTuple(args, "sO:set", &name, &value)) return nullptr;
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(C(self)->inst);
  Local<Value> jv;
  if (!ToJS(self, value, &jv)) return nullptr;
  Outcome out = C(self)->inst->CallHelper("assign", {C(self)->inst->Str(name), jv});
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
  NodeInstance::Scope scope(C(self)->inst);
  Outcome out = C(self)->inst->CallHelper("lookup", {C(self)->inst->Str(PyUnicode_AsUTF8AndSize(key, nullptr))});
  if (!out.ok()) { RaiseOutcome(self, out); return -1; }
  Local<Value> found;
  if (!out.value.As<v8::Object>()->Get(scope.context(), C(self)->inst->Str("found")).ToLocal(&found))
    return 0;
  return found->IsTrue() ? 1 : 0;
}

PyObject* Interp_keys(InterpObj* self, PyObject*) {
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(C(self)->inst);
  Outcome out = C(self)->inst->CallHelper("globalNames", {});
  if (!out.ok()) return RaiseOutcome(self, out);
  return ToPython(self, out.value, 0);
}

PyObject* Interp_globals(InterpObj* self, PyObject*) {
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(C(self)->inst);
  Outcome names = C(self)->inst->CallHelper("globalNames", {});
  if (!names.ok()) return RaiseOutcome(self, names);
  Local<v8::Array> arr = names.value.As<v8::Array>();
  Local<v8::Object> global = C(self)->inst->global();
  Local<v8::Context> ctx = scope.context();
  PyObject* dict = PyDict_New();
  if (!dict) return nullptr;
  for (uint32_t i = 0; i < arr->Length(); ++i) {
    Local<Value> k;
    if (!arr->Get(ctx, i).ToLocal(&k)) continue;
    Outcome v = C(self)->inst->GetProperty(global, k);
    if (!v.ok()) continue;
    PyObject* pk = PyStr(Utf8(C(self)->inst->isolate(), k));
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
  NodeInstance::Scope scope(C(self)->inst);
  Outcome out = C(self)->inst->CallHelper("require", {C(self)->inst->Str(spec)});
  if (!out.ok()) return RaiseOutcome(self, out);
  return WrapValue(self, out.value, Local<Value>());
}

PyObject* Interp_import_module(InterpObj* self, PyObject* args) {
  const char* spec;
  if (!PyArg_ParseTuple(args, "s:import_module", &spec)) return nullptr;
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(C(self)->inst);
  // importModule() returns settle(import(spec)): wait for it, then unpack.
  Outcome out = C(self)->inst->CallHelper("importModule", {C(self)->inst->Str(spec)});
  if (out.ok()) out = C(self)->inst->Await(out.value);
  if (out.ok() && out.value->IsObject()) {
    Local<v8::Object> s = out.value.As<v8::Object>();
    Local<Value> ok, v;
    Local<v8::Context> ctx = scope.context();
    if (s->Get(ctx, C(self)->inst->Str("ok")).ToLocal(&ok)) {
      bool success = ok->IsTrue();
      if (!s->Get(ctx, C(self)->inst->Str(success ? "value" : "error")).ToLocal(&v))
        v = v8::Undefined(C(self)->inst->isolate());
      out.status = success ? Outcome::kOk : Outcome::kJSError;
      out.value = v;
    }
  }
  if (!out.ok()) return RaiseOutcome(self, out);
  return WrapValue(self, out.value, Local<Value>());
}

PyObject* Interp_spin(InterpObj* self, PyObject*) {
  if (!CheckOpen(self)) return nullptr;
  NodeInstance::Scope scope(C(self)->inst);
  Outcome out = C(self)->inst->SpinEventLoop();
  if (!out.ok()) return RaiseOutcome(self, out);
  Py_RETURN_NONE;
}

// timeout=None -> NODEBRIDGE_EXIT_TIMEOUT (default 5 s); 0 -> wait forever.
bool ParseTimeout(PyObject* t, double* out) {
  *out = -1;
  if (t == Py_None) return true;
  double v = PyFloat_AsDouble(t);
  if (v == -1.0 && PyErr_Occurred()) return false;
  if (std::isnan(v) || v < 0) {
    PyErr_SetString(PyExc_ValueError, "timeout must be a non-negative number of seconds or None");
    return false;
  }
  *out = v;
  return true;
}

PyObject* Interp_close(InterpObj* self, PyObject* args, PyObject* kwargs) {
  static const char* kwlist[] = {"timeout", nullptr};
  PyObject* t = Py_None;
  if (!PyArg_ParseTupleAndKeywords(args, kwargs, "|O:close", const_cast<char**>(kwlist), &t)) return nullptr;
  double timeout;
  if (!ParseTimeout(t, &timeout)) return nullptr;
  CoreRelease(C(self), timeout, /*release_gil=*/true);
  Py_RETURN_NONE;
}

PyObject* Interp_shutdown(InterpObj* self, PyObject* args, PyObject* kwargs) {
  static const char* kwlist[] = {"timeout", nullptr};
  PyObject* t = Py_None;
  if (!PyArg_ParseTupleAndKeywords(args, kwargs, "|O:shutdown", const_cast<char**>(kwlist), &t)) return nullptr;
  double timeout;
  if (!ParseTimeout(t, &timeout)) return nullptr;
  CoreRelease(C(self), timeout, /*release_gil=*/true);
  if (C(self)->has_exit_code) return PyLong_FromLong(C(self)->exit_code);
  Py_RETURN_NONE;
}

PyObject* Interp_enter(InterpObj* self, PyObject*) {
  if (!CheckOpen(self)) return nullptr;
  Py_INCREF(Obj(self));
  return reinterpret_cast<PyObject*>(self);
}

PyObject* Interp_exit(InterpObj* self, PyObject*) {
  CoreRelease(C(self), -1, /*release_gil=*/true);
  Py_RETURN_FALSE;
}

PyObject* Interp_get_closed(InterpObj* self, void*) {
  return PyBool_FromLong(C(self)->inst == nullptr || !C(self)->inst->alive());
}

PyObject* Interp_get_cwd(InterpObj* self, void*) { return PyStr(C(self)->base_dir); }

PyObject* Interp_get_exit_code(InterpObj* self, void*) {
  if (C(self)->inst && !C(self)->inst->alive() && C(self)->inst->isolate()) {
    return PyLong_FromLong(C(self)->inst->exit_code());
  }
  if (!C(self)->inst && C(self)->has_exit_code) return PyLong_FromLong(C(self)->exit_code);
  Py_RETURN_NONE;
}

PyObject* Interp_get_timed_out(InterpObj* self, void*) { return PyBool_FromLong(C(self)->timed_out); }

PyObject* Interp_repr(InterpObj* self) {
  return PyUnicode_FromFormat("<nodebridge.NodeInterpreter cwd='%s'%s>",
                              C(self)->base_dir.c_str(),
                              (C(self)->inst && C(self)->inst->alive()) ? "" : " closed");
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
    {"close", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_close), METH_VARARGS | METH_KEYWORDS,
     "close(timeout=None)\n\nShut down like node.exe: run the event loop dry, emit 'beforeExit' (looping while it\n"
     "schedules work) and 'exit', then dispose the environment. The drain is cut short after\n"
     "`timeout` seconds (default: $NODEBRIDGE_EXIT_TIMEOUT, else 5; 0 = wait forever)."},
    {"shutdown", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_shutdown), METH_VARARGS | METH_KEYWORDS,
     "shutdown(timeout=None) -> int | None\n\nLike close(), and return the exit code node.exe would have used\n"
     "(process.exitCode / process.exit(code)). It never ends the Python process."},
    {"__enter__", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_enter), METH_NOARGS, nullptr},
    {"__exit__", (PyCFunction)(void (*)(void))NB_LOCKED(Interp_exit), METH_VARARGS, nullptr},
    {nullptr, nullptr, 0, nullptr}};

PyGetSetDef Interp_getset[] = {
    {"closed", (getter)(void (*)(void))NB_LOCKED(Interp_get_closed), nullptr, "True once closed or stopped", nullptr},
    {"cwd", (getter)(void (*)(void))NB_LOCKED(Interp_get_cwd), nullptr, "base directory for module resolution", nullptr},
    {"exit_code", (getter)(void (*)(void))NB_LOCKED(Interp_get_exit_code), nullptr,
     "process.exitCode / process.exit() code once closed or stopped, else None", nullptr},
    {"timed_out", (getter)(void (*)(void))NB_LOCKED(Interp_get_timed_out), nullptr,
     "True if the exit drain was cut short by the timeout", nullptr},
    {nullptr, nullptr, nullptr, nullptr, nullptr}};

PyType_Slot Interp_slots[] = {
    {Py_tp_new, (void*)Interp_new},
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

PyType_Spec Interp_spec = {"nodebridge.NodeInterpreter",
                           static_cast<int>(sizeof(InterpObj)), 0,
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

// Isolate lock held (or no interpreter).
void NodeObjRelease(NodeObj* self) {
  InterpObj* interp = D(self)->interp;
  Core* c = interp ? C(interp) : nullptr;
  if (c && c->inst && c->inst->isolate() && (D(self)->value || D(self)->holder)) {
    NodeInstance::Scope scope(c->inst);
    if (D(self)->value) D(self)->value->Reset();
    if (D(self)->holder) D(self)->holder->Reset();
  }
  delete D(self)->value;
  delete D(self)->holder;
  D(self)->value = nullptr;
  D(self)->holder = nullptr;
}

// Detach a NodeObject from its interpreter without ever blocking on the isolate lock (used
// by tp_dealloc / tp_clear, which run inside the GC; see "Concurrency model").
void NodeObjDetach(NodeObj* self) {
  InterpObj* interp = D(self)->interp;
  Core* c = interp ? C(interp) : nullptr;
  if (!c) {
    NodeObjRelease(self);  // no interpreter: nothing V8-side can be alive
  } else if (c->mu.try_lock()) {
    ++c->depth;
    {
      std::lock_guard<std::mutex> side(c->side);
      c->objects.erase(self);
    }
    NodeObjRelease(self);
    --c->depth;
    c->mu.unlock();
  } else {
    // Busy (another thread runs this isolate): queue the handles on the Core. Read them
    // under `side`, because CoreRelease resets them under the same mutex.
    std::lock_guard<std::mutex> side(c->side);
    c->objects.erase(self);
    if (D(self)->value) c->pending.push_back(D(self)->value);
    if (D(self)->holder) c->pending.push_back(D(self)->holder);
    D(self)->value = nullptr;
    D(self)->holder = nullptr;
  }
  D(self)->interp = nullptr;
  Py_XDECREF(Obj(interp));  // after unlocking: may deallocate the interpreter
}

// Not wrapped in NB_LOCKED (see "Concurrency model").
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

// Not wrapped in NB_LOCKED (see "Concurrency model").
int NodeObj_clear(NodeObj* self) {
  NodeObjDetach(self);  // drop the V8 handles while the interpreter is still reachable
  return 0;
}

PyObject* NodeObj_getitem_impl(NodeObj* self, PyObject* key, bool attr) {
  if (!NodeObjCheck(self)) return nullptr;
  NodeInstance* inst = C(D(self)->interp)->inst;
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
  NodeInstance* inst = C(D(self)->interp)->inst;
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

PyObject* NodeObj_call_vec(NodeObj* self, PyObject* const* args, Py_ssize_t nargs,
                           PyObject* kwnames, bool wait) {
  if (kwnames && PyTuple_GET_SIZE(kwnames) > 0) {
    PyErr_SetString(PyExc_TypeError, "JavaScript functions do not take keyword arguments");
    return nullptr;
  }
  if (!NodeObjCheck(self)) return nullptr;
  NodeInstance* inst = C(D(self)->interp)->inst;
  NodeInstance::Scope scope(inst);
  std::vector<Local<Value>> argv;
  argv.reserve(static_cast<size_t>(nargs));
  for (Py_ssize_t i = 0; i < nargs; ++i) {
    Local<Value> v;
    if (!ToJS(D(self)->interp, args[i], &v)) return nullptr;
    argv.push_back(v);
  }
  Local<Value> recv = D(self)->holder ? D(self)->holder->Get(inst->isolate())
                                   : Local<Value>(v8::Undefined(inst->isolate()));
  Outcome out = inst->Call(D(self)->value->Get(inst->isolate()), recv, argv, wait, /*release=*/true);
  if (!out.ok()) return RaiseOutcome(D(self)->interp, out);
  return WrapValue(D(self)->interp, out.value, Local<Value>());
}

PyObject* NodeObj_call(NodeObj* self, PyObject* args, PyObject* kwargs) {
  if (kwargs && PyDict_GET_SIZE(kwargs) > 0) {
    PyErr_SetString(PyExc_TypeError, "JavaScript functions do not take keyword arguments");
    return nullptr;
  }
  Py_ssize_t n = PyTuple_GET_SIZE(args);
  PyObject* const* p = n ? &PyTuple_GET_ITEM(args, 0) : nullptr;
  return NodeObj_call_vec(self, p, n, nullptr, false);
}

PyObject* NodeObj_call_method(NodeObj* self, PyObject* args) {
  Py_ssize_t n = PyTuple_GET_SIZE(args);
  PyObject* const* p = n ? &PyTuple_GET_ITEM(args, 0) : nullptr;
  return NodeObj_call_vec(self, p, n, nullptr, false);
}

#ifdef Py_tp_vectorcall
PyObject* NodeObj_vectorcall(PyObject* self, PyObject* const* args, size_t nargsf, PyObject* kwnames) {
  return NodeObj_call_vec(reinterpret_cast<NodeObj*>(self), args,
                          static_cast<Py_ssize_t>(PyVectorcall_NARGS(nargsf)), kwnames, false);
}
#endif

PyObject* NodeObj_wait(NodeObj* self, PyObject*) {
  if (!NodeObjCheck(self)) return nullptr;
  NodeInstance* inst = C(D(self)->interp)->inst;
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
  NodeInstance::Scope scope(C(D(self)->interp)->inst);
  return ToPython(D(self)->interp, D(self)->value->Get(C(D(self)->interp)->inst->isolate()), 0);
}

PyObject* NodeObj_keys(NodeObj* self, PyObject*) {
  if (!NodeObjCheck(self)) return nullptr;
  NodeInstance* inst = C(D(self)->interp)->inst;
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
  if (!D(self)->interp || !C(D(self)->interp)->inst || !C(D(self)->interp)->inst->alive() || !D(self)->value)
    return PyUnicode_FromString("<NodeObject (released)>");
  NodeInstance* inst = C(D(self)->interp)->inst;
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
#ifdef Py_tp_vectorcall
    {Py_tp_vectorcall, (void*)NB_LOCKED(NodeObj_vectorcall)},
#endif
    {Py_tp_getattro, (void*)NB_LOCKED(NodeObj_getattro)},
    {Py_tp_setattro, (void*)NB_LOCKED(NodeObj_setattro)},
    {Py_mp_subscript, (void*)NB_LOCKED(NodeObj_subscript)},
    {Py_mp_ass_subscript, (void*)NB_LOCKED(NodeObj_setitem_impl)},
    {Py_tp_doc, (void*)"Proxy for a JavaScript object living in a NodeInterpreter."},
    {0, nullptr}};

PyType_Spec NodeObj_spec = {"nodebridge.NodeObject",
                            static_cast<int>(sizeof(NodeObj)), 0,
                            Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC | Py_TPFLAGS_IMMUTABLETYPE |
                                Py_TPFLAGS_DISALLOW_INSTANTIATION,  // only created by the bridge
                            NodeObj_slots};

// ---------------------------------------------------------------------------
// module
// ---------------------------------------------------------------------------
// Shut down every still-open NodeInterpreter of this module object (= this Python
// interpreter), node.exe style. Public as nodebridge.shutdown(timeout=None); the atexit hook
// calls it as well. Interpreters of other (sub)interpreters are not touched.
PyObject* ShutdownAll(PyObject* module, double timeout) {
  ModState* st = static_cast<ModState*>(PyModule_GetState(module));
  if (!st || !st->registry) Py_RETURN_NONE;
  std::shared_ptr<Registry> reg = *st->registry;
  std::vector<std::shared_ptr<Core>> live;
  {
    std::lock_guard<std::mutex> lock(reg->mu);
    for (auto& kv : reg->live)
      if (std::shared_ptr<Core> c = kv.second.lock()) live.push_back(std::move(c));
  }
  for (std::shared_ptr<Core>& c : live) {
    IsolateGuard guard(c.get());
    CoreRelease(c.get(), timeout, /*release_gil=*/true);
  }
  live.clear();  // may run ~Core of interpreters deallocated meanwhile (already closed)
  Py_RETURN_NONE;
}

PyObject* mod_shutdown(PyObject* module, PyObject* args, PyObject* kwargs) {
  static const char* kwlist[] = {"timeout", nullptr};
  PyObject* t = Py_None;
  if (!PyArg_ParseTupleAndKeywords(args, kwargs, "|O:shutdown", const_cast<char**>(kwlist), &t)) return nullptr;
  double timeout;
  if (!ParseTimeout(t, &timeout)) return nullptr;
  return ShutdownAll(module, timeout);
}

// atexit hook: a builtin function object created with PyCFunction_New from this static
// PyMethodDef with the module object as `self`, and handed to atexit.register directly.
// Every (sub)interpreter that imports nodebridge registers its own (bound to its own module
// object), and atexit runs it while that interpreter is still fully alive -- before
// Py_FinalizeEx / Py_EndInterpreter tear it down -- shutting down only its interpreters.
PyObject* mod_atexit(PyObject* module, PyObject*) {
  PyObject* r = ShutdownAll(module, -1);
  // The interpreter is going away: wait for in-flight JS -> Python callbacks (other threads),
  // let pybridge release its Python objects, and make every later callback fail with a JS
  // exception instead of attaching (also those of environments created by later atexit
  // callbacks).
  ModState* st = static_cast<ModState*>(PyModule_GetState(module));
  if (st && st->registry) CloseCallbacks(st->registry->get());
  return r;
}

PyMethodDef atexit_def = {"_atexit_shutdown", mod_atexit, METH_NOARGS,
                          "nodebridge atexit hook: shut down this interpreter's NodeInterpreters"};

PyObject* mod_node_version(PyObject*, PyObject*) {
  return PyUnicode_FromString(NODE_VERSION);
}

PyMethodDef module_methods[] = {
    {"shutdown", (PyCFunction)(void (*)(void))mod_shutdown, METH_VARARGS | METH_KEYWORDS,
     "shutdown(timeout=None): shut down every open NodeInterpreter of this Python interpreter\n"
     "like node.exe exits (also done automatically by an atexit hook)"},
    {"node_version", mod_node_version, METH_NOARGS, "Node.js version compiled against"},
    {nullptr, nullptr, 0, nullptr}};


int Module_exec(PyObject* m) {
  // Works in any (sub)interpreter, including ones with their own GIL: all Python state is
  // per module object; Node.js is initialised once per process and shared (nodewrapper.cc).
  ModState* st = static_cast<ModState*>(PyModule_GetState(m));
  if (!st) return -1;
  st->registry = new (std::nothrow) std::shared_ptr<Registry>(std::make_shared<Registry>());
  if (!st->registry) {
    PyErr_NoMemory();
    return -1;
  }
  // Same functions for every interpreter: they act on the owner record of the instance.
  nodebridge::SetHostThreadHooks(LeavePython, EnterPython);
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
      PyModule_AddStringConstant(m, "NODE_VERSION", NODE_VERSION) < 0) {
    return -1;  // state is released by m_clear/m_free when the half-built module dies
  }
  // node.exe drains the event loop and emits beforeExit/exit when the process ends; do the
  // same when this Python interpreter exits. atexit callbacks run LIFO before finalization.
  PyObject* hook = PyCFunction_New(&atexit_def, m);
  PyObject* atexit_mod = hook ? PyImport_ImportModule("atexit") : nullptr;
  PyObject* r = atexit_mod ? PyObject_CallMethod(atexit_mod, "register", "O", hook) : nullptr;
  Py_XDECREF(hook);
  Py_XDECREF(atexit_mod);
  if (!r) return -1;
  Py_DECREF(r);
  return 0;
}

int Module_traverse(PyObject* m, visitproc visit, void* arg) {
  ModState* st = static_cast<ModState*>(PyModule_GetState(m));
  if (st) {
    Py_VISIT(reinterpret_cast<PyObject*>(st->interp_type));
    Py_VISIT(reinterpret_cast<PyObject*>(st->nodeobj_type));
    Py_VISIT(st->jserror);
  }
  return 0;
}

int Module_clear(PyObject* m) {
  ModState* st = static_cast<ModState*>(PyModule_GetState(m));
  if (st) {
    Py_CLEAR(st->jserror);
    Py_CLEAR(st->nodeobj_type);
    Py_CLEAR(st->interp_type);
  }
  return 0;
}

void Module_free(void* m) {
  PyObject* mod = static_cast<PyObject*>(m);
  Module_clear(mod);
  ModState* st = static_cast<ModState*>(PyModule_GetState(mod));
  if (st && st->registry) {
    CloseCallbacks(st->registry->get());  // normally done by the atexit hook already
    delete st->registry;  // open Cores keep the Registry itself alive
    st->registry = nullptr;
  }
}

PyModuleDef_Slot module_slots[] = {
    {Py_mod_exec, reinterpret_cast<void*>(Module_exec)},
#if PY_VERSION_HEX >= 0x030C0000
    {Py_mod_multiple_interpreters, Py_MOD_PER_INTERPRETER_GIL_SUPPORTED},
#endif
#if PY_VERSION_HEX >= 0x030D0000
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

// Owner registry lookups for pybridge (see nodebridge_owner.h). C linkage, exported from the
// extension module so pybridge can find them in the loaded module (GetProcAddress / dlsym).
#if defined(_WIN32)
#define NODEBRIDGE_EXPORT __declspec(dllexport)
#else
#define NODEBRIDGE_EXPORT __attribute__((visibility("default")))
#endif

extern "C" NODEBRIDGE_EXPORT nodebridge_owner* nodebridge_owner_acquire(uint64_t address) {
  std::lock_guard<std::mutex> lock(g_owners_mu);
  auto it = g_owners->find(static_cast<uintptr_t>(address));
  if (it == g_owners->end()) return nullptr;
  it->second->refs.fetch_add(1);  // under g_owners_mu: the Core's reference is still held
  return it->second;
}

extern "C" NODEBRIDGE_EXPORT void nodebridge_owner_release(nodebridge_owner* owner) {
  OwnerRelease(static_cast<Owner*>(owner));
}

PyMODINIT_FUNC PyInit_nodebridge(void) { return PyModuleDef_Init(&module_def); }
