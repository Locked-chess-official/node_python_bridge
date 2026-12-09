// nodewrapper.cc -- see include/nodewrapper.h for the design overview.
#include "nodewrapper.h"

#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdlib>
#include <mutex>
#include <string>
#include <thread>
#include <utility>

// Generated at build time from src/js/bootstrap.js and third_party/acorn/*.js
// (see tools/embed_js.py, invoked by setup.py).
#include "nodebridge_js.h"

namespace nodebridge {

using v8::Context;
using v8::EscapableHandleScope;
using v8::Function;
using v8::Isolate;
using v8::Local;
using v8::MaybeLocal;
using v8::Object;
using v8::Promise;
using v8::String;
using v8::TryCatch;
using v8::Value;

// ---------------------------------------------------------------------------
// Process-wide initialisation
// ---------------------------------------------------------------------------
namespace {
std::mutex g_init_mutex;
std::shared_ptr<node::InitializationResult> g_init;
std::string g_init_error;
}  // namespace

node::MultiIsolatePlatform* EnsureNodeProcess(std::string* error) {
  std::lock_guard<std::mutex> lock(g_init_mutex);
  if (!g_init && g_init_error.empty()) {
    std::vector<std::string> args = {"python"};
    // Python owns stdio and signal handling; NODE_OPTIONS is still honoured.
    g_init = node::InitializeOncePerProcess(
        args,
        {node::ProcessInitializationFlags::kNoStdioInitialization,
         node::ProcessInitializationFlags::kNoDefaultSignalHandling,
         node::ProcessInitializationFlags::kNoPrintHelpOrVersionOutput});
    if (g_init->early_return() || !g_init->errors().empty()) {
      g_init_error = "node::InitializeOncePerProcess failed:";
      for (const std::string& e : g_init->errors()) g_init_error += "\n  " + e;
    } else if (g_init->platform() == nullptr) {
      g_init_error = "node::InitializeOncePerProcess did not create a platform";
    }
  }
  if (!g_init_error.empty()) {
    if (error) *error = g_init_error;
    return nullptr;
  }
  return g_init->platform();
}

// ---------------------------------------------------------------------------
// Host thread-state hooks (see nodewrapper.h)
// ---------------------------------------------------------------------------
namespace {
std::atomic<void* (*)(void*)> g_host_leave{nullptr};
std::atomic<void (*)(void*, void*)> g_host_enter{nullptr};

// Leaves the host thread state for the lifetime of the object (if requested and possible).
// Only V8 / libuv / Node.js work may happen while it is alive -- except through the host's
// own re-entry protocol (e.g. pybridge attaching via nodebridge_owner).
class HostUnlock {
 public:
  HostUnlock(void* ctx, bool want) : ctx_(ctx) {
    void* (*leave)(void*) = g_host_leave.load(std::memory_order_acquire);
    enter_ = g_host_enter.load(std::memory_order_acquire);
    if (!want || !ctx_ || !leave || !enter_) return;
    token_ = leave(ctx_);  // nullptr: nothing to release
  }
  ~HostUnlock() {
    if (token_) enter_(ctx_, token_);
  }
  HostUnlock(const HostUnlock&) = delete;
  HostUnlock& operator=(const HostUnlock&) = delete;

 private:
  void* ctx_;
  void (*enter_)(void*, void*) = nullptr;
  void* token_ = nullptr;
};
}  // namespace

void SetHostThreadHooks(void* (*leave)(void*), void (*enter)(void*, void*)) {
  g_host_enter.store(enter, std::memory_order_release);
  g_host_leave.store(leave, std::memory_order_release);
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
namespace {

MaybeLocal<Function> CompileEmbedded(Local<Context> ctx, const unsigned char* data,
                                     size_t len, const char* name,
                                     std::vector<const char*> params) {
  Isolate* iso = Isolate::GetCurrent();
  Local<String> src;
  if (!String::NewFromUtf8(iso, reinterpret_cast<const char*>(data),
                           v8::NewStringType::kNormal, static_cast<int>(len))
           .ToLocal(&src)) {
    return {};
  }
#if V8_MAJOR_VERSION >= 12
  v8::ScriptOrigin origin(String::NewFromUtf8(iso, name).ToLocalChecked());
#else
  v8::ScriptOrigin origin(iso, String::NewFromUtf8(iso, name).ToLocalChecked());
#endif
  v8::ScriptCompiler::Source source(src, origin);
  std::vector<Local<String>> names;
  for (const char* p : params) names.push_back(String::NewFromUtf8(iso, p).ToLocalChecked());
  return v8::ScriptCompiler::CompileFunction(ctx, &source, names.size(), names.data(), 0,
                                             nullptr);
}

// Evaluate a UMD bundle (acorn / acorn-walk) and return module.exports.
MaybeLocal<Value> LoadUmd(Local<Context> ctx, const unsigned char* data, size_t len,
                          const char* name) {
  Isolate* iso = Isolate::GetCurrent();
  Local<Function> fn;
  if (!CompileEmbedded(ctx, data, len, name, {"module", "exports"}).ToLocal(&fn)) return {};
  Local<Object> module = Object::New(iso);
  Local<Object> exports = Object::New(iso);
  Local<String> key = String::NewFromUtf8Literal(iso, "exports");
  if (module->Set(ctx, key, exports).IsNothing()) return {};
  Local<Value> argv[] = {module, exports};
  if (fn->Call(ctx, v8::Undefined(iso), 2, argv).IsEmpty()) return {};
  return module->Get(ctx, key);
}

std::string ExceptionText(Isolate* iso, Local<Context> ctx, const TryCatch& tc) {
  Local<Value> ex = tc.Exception();
  if (ex.IsEmpty()) return "unknown error";
  Local<Value> stack;
  if (ex->IsObject() &&
      ex.As<Object>()->Get(ctx, String::NewFromUtf8Literal(iso, "stack")).ToLocal(&stack) &&
      stack->IsString()) {
    return *String::Utf8Value(iso, stack);
  }
  String::Utf8Value s(iso, ex);
  return *s ? *s : "unknown error";
}

}  // namespace

// ---------------------------------------------------------------------------
// NodeInstance
// ---------------------------------------------------------------------------
NodeInstance::Scope::Scope(NodeInstance* inst)
    : locker_(inst->isolate_),
      isolate_scope_(inst->isolate_),
      handle_scope_(inst->isolate_),
      context_(inst->setup_->context()),
      context_scope_(context_) {}

std::unique_ptr<NodeInstance> NodeInstance::Create(const std::string& base_dir,
                                                   const std::vector<std::string>& argv,
                                                   const std::vector<std::string>& exec_argv,
                                                   std::string* error) {
  node::MultiIsolatePlatform* platform = EnsureNodeProcess(error);
  if (!platform) return nullptr;

  std::vector<std::string> args = {"python"};
  args.insert(args.end(), argv.begin(), argv.end());
  std::vector<std::string> errors;
  // Not kOwnsProcessState: several environments live in this process and
  // none of them may e.g. call the real exit() or change the process cwd.
  auto flags = static_cast<node::EnvironmentFlags::Flags>(
      node::EnvironmentFlags::kNoStartDebugSignalHandler);
  std::unique_ptr<node::CommonEnvironmentSetup> setup =
      node::CommonEnvironmentSetup::Create(platform, &errors, args, exec_argv, flags);
  if (!setup) {
    if (error) {
      *error = "failed to create Node.js environment:";
      for (const std::string& e : errors) *error += "\n  " + e;
    }
    return nullptr;
  }

  std::unique_ptr<NodeInstance> inst(new NodeInstance());
  inst->setup_ = std::move(setup);
  inst->platform_ = platform;
  inst->isolate_ = inst->setup_->isolate();
  inst->env_ = inst->setup_->env();

  NodeInstance* self = inst.get();
  // process.exit() must only stop this environment, never the Python process.
  node::SetProcessExitHandler(inst->env_, [self](node::Environment* env, int code) {
    self->exit_code_ = code;
    self->stopped_ = true;
    node::Stop(env);
  });

  std::string boot_error;
  {
    Scope scope(inst.get());
    Isolate* iso = inst->isolate_;
    Local<Context> ctx = scope.context();
    MaybeLocal<Value> loaded = node::LoadEnvironment(
        inst->env_,
        [&](const node::StartExecutionCallbackInfo& info) -> MaybeLocal<Value> {
          EscapableHandleScope hs(iso);
          TryCatch tc(iso);
          Local<Value> acorn, walk, result;
          Local<Function> boot;
          Local<Object> options = Object::New(iso);
          bool ok =
              LoadUmd(ctx, nodebridge_js::kAcorn, sizeof(nodebridge_js::kAcorn),
                      "nodebridge:acorn.js")
                  .ToLocal(&acorn) &&
              LoadUmd(ctx, nodebridge_js::kWalk, sizeof(nodebridge_js::kWalk),
                      "nodebridge:walk.js")
                  .ToLocal(&walk) &&
              options
                  ->Set(ctx, String::NewFromUtf8Literal(iso, "base"),
                        String::NewFromUtf8(iso, base_dir.c_str()).ToLocalChecked())
                  .IsJust() &&
              CompileEmbedded(ctx, nodebridge_js::kBootstrap,
                              sizeof(nodebridge_js::kBootstrap), "nodebridge:bootstrap.js",
                              {"process", "require", "acorn", "walk", "options"})
                  .ToLocal(&boot);
          if (ok) {
            Local<Value> argv2[] = {info.process_object, info.native_require, acorn, walk,
                                    options};
            ok = boot->Call(ctx, v8::Undefined(iso), 5, argv2).ToLocal(&result);
          }
          if (!ok) {
            boot_error = tc.HasCaught() ? ExceptionText(iso, ctx, tc)
                                        : std::string("bootstrap failed");
            return {};
          }
          return hs.Escape(result);
        });
    Local<Value> bridge;
    if (loaded.ToLocal(&bridge) && bridge->IsObject()) {
      inst->bridge_.Reset(iso, bridge.As<Object>());
    } else if (boot_error.empty()) {
      boot_error = "node::LoadEnvironment failed";
    }
  }
  if (!boot_error.empty()) {
    if (error) *error = "nodebridge bootstrap failed: " + boot_error;
    inst->Close();
    return nullptr;
  }
  return inst;
}

NodeInstance::~NodeInstance() { Close(); }

double ExitTimeoutSeconds(double requested) {
  if (requested >= 0) return requested;
  constexpr double kDefault = 5.0;
  const char* s = std::getenv("NODEBRIDGE_EXIT_TIMEOUT");
  if (!s || !*s) return kDefault;
  char* end = nullptr;
  double v = std::strtod(s, &end);
  if (end == s || *end != '\0' || std::isnan(v) || v < 0) return kDefault;
  if (v > 1e9) return 0;  // effectively unlimited
  return v;
}

namespace {
// Calls node::Stop(env) once `seconds` have elapsed unless Finish() comes first.
// node::Stop is safe from any thread: it terminates JS execution and wakes the loop.
class DrainWatchdog {
 public:
  DrainWatchdog(node::Environment* env, double seconds) {
    if (seconds <= 0) return;
    thread_ = std::thread([this, env, seconds] {
      std::unique_lock<std::mutex> lock(mutex_);
      if (!cv_.wait_for(lock, std::chrono::duration<double>(seconds), [this] { return done_; })) {
        fired_ = true;
        node::Stop(env);
      }
    });
  }
  // Joins the thread; returns true if the timeout fired.
  bool Finish() {
    {
      std::lock_guard<std::mutex> lock(mutex_);
      done_ = true;
    }
    cv_.notify_all();
    if (thread_.joinable()) thread_.join();
    return fired_;
  }
  ~DrainWatchdog() { Finish(); }

 private:
  std::mutex mutex_;
  std::condition_variable cv_;
  bool done_ = false;
  bool fired_ = false;
  std::thread thread_;
};
}  // namespace

void NodeInstance::RequestStop() {
  if (!setup_ || !env_) return;
  stopped_ = true;
  node::Stop(env_);
}

const ShutdownInfo& NodeInstance::Drain(const ShutdownOptions& opt) {
  if (!setup_ || drained_ || draining_) return info_;
  if (stopped_ || bridge_.IsEmpty()) {
    // process.exit() already ran, or the bootstrap never completed: nothing to drain.
    drained_ = true;
    info_.exited_by_js = stopped_;
    info_.exit_code = exit_code_;
    stopped_ = true;
    return info_;
  }
  draining_ = true;
  {
    Scope scope(this);
    {
      // From here on uncaught errors are reported like node.exe does (stderr + exit 1).
      TryCatch tc(isolate_);
      CallHelper("beginShutdown", {});
    }
    DrainWatchdog watchdog(env_, ExitTimeoutSeconds(opt.timeout));
    void* token = opt.release_gil ? opt.release_gil() : nullptr;
    // EmitProcessBeforeExit / uv_run / re-spin while alive / EmitProcessExit.
    v8::Maybe<int> r = node::SpinEventLoop(env_);
    bool fired = watchdog.Finish();
    if (opt.acquire_gil) opt.acquire_gil(token);
    if (r.IsJust()) {
      exit_code_ = r.FromJust();  // honours process.exitCode
      info_.exit_code = exit_code_;
    } else if (fired) {
      info_.timed_out = true;
      exit_code_ = info_.exit_code = 1;
    } else {
      info_.exited_by_js = true;  // process.exit(code) / Python-side close during the drain
      info_.exit_code = exit_code_;
    }
  }
  stopped_ = true;
  draining_ = false;
  drained_ = true;
  return info_;
}

void NodeInstance::Close() {
  if (!setup_) return;
  Drain(ShutdownOptions());  // no-op when already drained / stopped
  {
    Scope scope(this);
    bridge_.Reset();
    node::Stop(env_);  // cleanup hooks run in FreeEnvironment below
  }
  stopped_ = true;
  setup_.reset();  // FreeEnvironment: cleanup hooks + AtExit, then isolate/loop disposal
  env_ = nullptr;
  isolate_ = nullptr;
}

Local<Context> NodeInstance::context() const { return setup_->context(); }

bool NodeInstance::DefineHiddenPointer(const char* key, void* data) {
  if (!setup_) return false;
  Scope scope(this);
  TryCatch tc(isolate_);
  Local<v8::Symbol> sym = v8::Symbol::For(isolate_, Str(key));
  // A BigInt, not a v8::External: Node-API wraps the data of its own externals
  // (napi_get_value_external cannot read a plain v8::External).
  Local<v8::BigInt> ptr = v8::BigInt::NewFromUnsigned(
      isolate_, static_cast<uint64_t>(reinterpret_cast<uintptr_t>(data)));
  auto attrs = static_cast<v8::PropertyAttribute>(v8::ReadOnly | v8::DontEnum | v8::DontDelete);
  return global()->DefineOwnProperty(scope.context(), sym, ptr, attrs).FromMaybe(false);
}

Local<Object> NodeInstance::global() const { return setup_->context()->Global(); }

Local<String> NodeInstance::Str(const std::string& s) const {
  return String::NewFromUtf8(isolate_, s.data(), v8::NewStringType::kNormal,
                             static_cast<int>(s.size()))
      .ToLocalChecked();
}

void NodeInstance::DrainMicrotasks() {
  // Closing an outermost CallbackScope runs process.nextTick callbacks and
  // the microtask queue, exactly as after any Node.js callback.
  node::CallbackScope cbs(env_, Object::New(isolate_), {0, 0});
}

template <typename F>
Outcome NodeInstance::Invoke(F&& fn, bool release) {
  Outcome out;
  if (!alive()) {
    out.status = Outcome::kTerminated;
    out.message = "the Node.js interpreter has been stopped or closed";
    return out;
  }
  bool terminated = false;
  {
    // Declared first, so the host thread state is re-entered only after the CallbackScope
    // below has run nextTicks / microtasks (JS as well).
    HostUnlock unlock(host_ctx_, release);
    // CallbackScope: makes this look like a regular Node.js callback, so the
    // nextTick queue and microtasks run when it closes. Our own TryCatch is
    // inside it so exceptions are reported to Python rather than treated as
    // uncaught exceptions.
    node::CallbackScope cbs(env_, Object::New(isolate_), {0, 0});
    TryCatch tc(isolate_);
    MaybeLocal<Value> r = fn();
    if (!r.IsEmpty()) {
      out.status = Outcome::kOk;
      out.value = r.ToLocalChecked();
    } else if (tc.HasTerminated() || isolate_->IsExecutionTerminating()) {
      terminated = true;
    } else if (tc.HasCaught()) {
      out.status = Outcome::kJSError;
      out.value = tc.Exception();
    } else {
      out.status = Outcome::kInternalError;
      out.message = "JavaScript call returned no value";
    }
  }
  if (terminated || stopped_) {
    stopped_ = true;
    out.status = Outcome::kTerminated;
    out.value = Local<Value>();
    out.message = "the Node.js environment was stopped (process.exit(" +
                  std::to_string(exit_code_) + ") or termination)";
  }
  return out;
}

Outcome NodeInstance::CheckUncaught(Outcome out) {
  if (!out.ok() || !alive()) return out;
  Local<Context> ctx = context();
  Local<Object> bridge = bridge_.Get(isolate_);
  Local<Value> fn;
  if (!bridge->Get(ctx, Str("takeUncaught")).ToLocal(&fn) || !fn->IsFunction()) return out;
  Outcome u = Invoke([&]() { return fn.As<Function>()->Call(ctx, bridge, 0, nullptr); });
  if (u.ok() && u.value->IsObject()) {
    Local<Value> err;
    if (u.value.As<Object>()->Get(ctx, Str("error")).ToLocal(&err)) {
      Outcome e;
      e.status = Outcome::kJSError;
      e.value = err;
      e.message = "uncaught exception";
      return e;
    }
  }
  if (u.status == Outcome::kTerminated) return u;
  return out;
}

Outcome NodeInstance::UnpackSettled(Local<Value> settled) {
  Outcome out;
  Local<Context> ctx = context();
  if (!settled->IsObject()) {
    out.status = Outcome::kInternalError;
    out.message = "unexpected settle() result";
    return out;
  }
  Local<Object> o = settled.As<Object>();
  Local<Value> ok;
  if (!o->Get(ctx, Str("ok")).ToLocal(&ok)) {
    out.status = Outcome::kInternalError;
    out.message = "unexpected settle() result";
    return out;
  }
  bool success = ok->IsTrue();
  Local<Value> v;
  if (!o->Get(ctx, Str(success ? "value" : "error")).ToLocal(&v)) v = v8::Undefined(isolate_);
  out.status = success ? Outcome::kOk : Outcome::kJSError;
  out.value = v;
  return out;
}

Outcome NodeInstance::WaitForSettled(Local<Promise> promise) {
  Outcome out;
  // Spinning the loop runs arbitrary JS (timers, I/O callbacks, ...): leave the host.
  HostUnlock unlock(host_ctx_, true);
  node::MultiIsolatePlatform* platform = platform_;
  uv_loop_t* loop = setup_->event_loop();
  while (promise->State() == Promise::kPending) {
    if (!alive()) break;
    platform->DrainTasks(isolate_);
    if (promise->State() != Promise::kPending || !alive()) break;
    if (!uv_loop_alive(loop)) {
      DrainMicrotasks();
      platform->DrainTasks(isolate_);
      if (promise->State() != Promise::kPending || !alive()) break;
      if (!uv_loop_alive(loop)) {
        out.status = Outcome::kInternalError;
        out.message =
            "the promise is still pending but the Node.js event loop has no more work, "
            "so it can never settle";
        return out;
      }
    }
    uv_run(loop, UV_RUN_ONCE);
  }
  if (!alive()) {
    out.status = Outcome::kTerminated;
    out.message = "the Node.js environment was stopped (process.exit(" +
                  std::to_string(exit_code_) + ") or termination)";
    return out;
  }
  return UnpackSettled(promise->Result());
}

Outcome NodeInstance::Await(Local<Value> value) {
  if (value.IsEmpty() || !value->IsPromise()) {
    Outcome out;
    out.status = Outcome::kOk;
    out.value = value.IsEmpty() ? Local<Value>(v8::Undefined(isolate_)) : value;
    return out;
  }
  Outcome s = CallHelper("settle", {value});
  if (!s.ok()) return s;
  if (!s.value->IsPromise()) {
    s.status = Outcome::kInternalError;
    s.message = "settle() did not return a promise";
    return s;
  }
  return CheckUncaught(WaitForSettled(s.value.As<Promise>()));
}

Outcome NodeInstance::Call(Local<Value> fn, Local<Value> recv,
                           std::vector<Local<Value>>& args, bool await_result, bool release) {
  Local<Context> ctx = context();
  if (fn.IsEmpty() || !fn->IsFunction()) {
    Outcome out;
    out.status = Outcome::kJSError;
    out.value = v8::Exception::TypeError(Str("object is not a function"));
    return out;
  }
  Outcome out = Invoke([&]() {
    return fn.As<Function>()->Call(ctx, recv, static_cast<int>(args.size()), args.data());
  }, release);
  if (out.ok() && await_result) return Await(out.value);
  return CheckUncaught(out);
}

Outcome NodeInstance::CallHelper(const char* name, std::vector<Local<Value>> args,
                                 bool await_result, bool release) {
  Outcome out;
  if (!alive()) {
    out.status = Outcome::kTerminated;
    out.message = "the Node.js interpreter has been stopped or closed";
    return out;
  }
  Local<Object> bridge = bridge_.Get(isolate_);
  Local<Value> fn;
  if (!bridge->Get(context(), Str(name)).ToLocal(&fn)) {
    out.status = Outcome::kInternalError;
    out.message = std::string("missing bridge helper ") + name;
    return out;
  }
  return Call(fn, bridge, args, await_result, release);
}

Outcome NodeInstance::GetProperty(Local<Value> obj, Local<Value> key) {
  Local<Context> ctx = context();
  if (!obj->IsObject()) {
    // primitives: go through Object() boxing (e.g. "abc".length)
    Local<Object> boxed;
    if (!obj->ToObject(ctx).ToLocal(&boxed)) {
      Outcome out;
      out.status = Outcome::kJSError;
      out.value = v8::Exception::TypeError(Str("cannot read properties of null/undefined"));
      return out;
    }
    obj = boxed;
  }
  Local<Object> o = obj.As<Object>();
  return CheckUncaught(Invoke([&]() { return o->Get(ctx, key); }));
}

Outcome NodeInstance::SetProperty(Local<Value> obj, Local<Value> key, Local<Value> value) {
  Local<Context> ctx = context();
  if (!obj->IsObject()) {
    Outcome out;
    out.status = Outcome::kJSError;
    out.value = v8::Exception::TypeError(Str("cannot set a property on a primitive"));
    return out;
  }
  Local<Object> o = obj.As<Object>();
  return CheckUncaught(Invoke([&]() -> MaybeLocal<Value> {
    if (o->Set(ctx, key, value).IsNothing()) return {};
    return value;
  }));
}

Outcome NodeInstance::HasProperty(Local<Value> obj, Local<Value> key) {
  Local<Context> ctx = context();
  if (!obj->IsObject()) {
    Outcome out;
    out.status = Outcome::kOk;
    out.value = v8::False(isolate_);
    return out;
  }
  Local<Object> o = obj.As<Object>();
  return Invoke([&]() -> MaybeLocal<Value> {
    v8::Maybe<bool> has = o->Has(ctx, key);
    if (has.IsNothing()) return {};
    return v8::Boolean::New(isolate_, has.FromJust());
  });
}

Outcome NodeInstance::Run(const std::string& code, const std::string& filename,
                          bool await_result) {
  std::vector<Local<Value>> args = {
      Str(code), filename.empty() ? Local<Value>(v8::Undefined(isolate_))
                                  : Local<Value>(Str(filename))};
  // evaluate() runs the user's code: leave the host thread state meanwhile.
  Outcome out = CallHelper("evaluate", args, /*await_result=*/false, /*release=*/true);
  if (!out.ok()) return out;
  Local<Context> ctx = context();
  if (!out.value->IsObject()) {
    out.status = Outcome::kInternalError;
    out.message = "unexpected evaluate() result";
    return out;
  }
  Local<Object> r = out.value.As<Object>();
  Local<Value> is_async, v;
  if (!r->Get(ctx, Str("async")).ToLocal(&is_async)) is_async = v8::False(isolate_);
  if (is_async->IsTrue()) {
    Local<Value> p;
    if (!r->Get(ctx, Str("promise")).ToLocal(&p) || !p->IsPromise()) {
      out.status = Outcome::kInternalError;
      out.message = "unexpected evaluate() result";
      return out;
    }
    out = CheckUncaught(WaitForSettled(p.As<Promise>()));
  } else {
    if (!r->Get(ctx, Str("value")).ToLocal(&v)) v = v8::Undefined(isolate_);
    out.value = v;
  }
  if (out.ok() && await_result) out = Await(out.value);
  return out;
}

Outcome NodeInstance::SpinEventLoop() {
  Outcome out;
  if (!alive()) {
    out.status = Outcome::kTerminated;
    out.message = "the Node.js interpreter has been stopped or closed";
    return out;
  }
  node::MultiIsolatePlatform* platform = platform_;
  uv_loop_t* loop = setup_->event_loop();
  HostUnlock unlock(host_ctx_, true);
  do {
    uv_run(loop, UV_RUN_DEFAULT);
    if (!alive()) break;
    platform->DrainTasks(isolate_);
  } while (alive() && uv_loop_alive(loop));
  if (!alive()) {
    out.status = Outcome::kTerminated;
    out.message = "the Node.js environment was stopped (process.exit(" +
                  std::to_string(exit_code_) + ") or termination)";
    return out;
  }
  out.status = Outcome::kOk;
  out.value = v8::Undefined(isolate_);
  return CheckUncaught(out);
}

}  // namespace nodebridge
