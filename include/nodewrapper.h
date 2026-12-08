// nodewrapper.h -- embedding Node.js (libnode) for the Python side.
//
// Design
//   * One process-wide Node/V8 initialisation (node::InitializeOncePerProcess)
//     providing a single node::MultiIsolatePlatform.
//   * Every NodeInstance owns its own node::CommonEnvironmentSetup, i.e. its
//     own v8::Isolate, v8::Context, uv event loop and node::Environment.
//     -> code run on one instance always sees the same global namespace,
//        different instances are fully isolated from each other.
//   * Code is evaluated through a small JS bootstrap (src/js/bootstrap.js) that
//     uses vm.runInThisContext + Node's default ESM loader, so `import()` and
//     (after source transformation) static `import` statements work.
#pragma once

#ifndef NODEWRAPPER_H
#define NODEWRAPPER_H

#include <node.h>
#include <uv.h>
#include <v8.h>

#include <functional>
#include <memory>
#include <string>
#include <vector>

namespace nodebridge {

// Initialise Node.js for this process (idempotent). Returns the shared
// platform, or nullptr and fills *error.
node::MultiIsolatePlatform* EnsureNodeProcess(std::string* error);

// Exit-time drain budget in seconds. `requested` >= 0 wins; otherwise the
// NODEBRIDGE_EXIT_TIMEOUT environment variable (default 5). 0 = wait forever.
double ExitTimeoutSeconds(double requested);

// How NodeInstance::Drain / Close wind the environment down (node.exe-style).
struct ShutdownOptions {
  double timeout = -1;  // seconds; < 0 -> ExitTimeoutSeconds() default, 0 -> no limit
  // Optional hooks to leave/re-enter the Python GIL around the event-loop spin
  // (JS -> Python callbacks use PyGILState_Ensure, so this is safe). Empty = keep it.
  std::function<void*()> release_gil;
  std::function<void(void*)> acquire_gil;
};

struct ShutdownInfo {
  int exit_code = 0;          // process.exitCode / process.exit(code) as node.exe would exit
  bool exited_by_js = false;  // process.exit() (or Python-side close) ended the run
  bool timed_out = false;     // the drain hit the timeout and was cut short via node::Stop
};

// Result of anything that executes JavaScript.
struct Outcome {
  enum Status { kOk, kJSError, kTerminated, kInternalError };
  Status status = kInternalError;
  v8::Local<v8::Value> value;  // result (kOk) or thrown value (kJSError)
  std::string message;         // for kTerminated / kInternalError
  bool ok() const { return status == kOk; }
};

class NodeInstance {
 public:
  static std::unique_ptr<NodeInstance> Create(const std::string& base_dir,
                                              const std::vector<std::string>& argv,
                                              const std::vector<std::string>& exec_argv,
                                              std::string* error);
  ~NodeInstance();

  NodeInstance(const NodeInstance&) = delete;
  NodeInstance& operator=(const NodeInstance&) = delete;

  // Locks and enters this instance's isolate + context. Every method below
  // (except Close/alive) must be called while a Scope is alive.
  class Scope {
   public:
    explicit Scope(NodeInstance* inst);
    v8::Local<v8::Context> context() const { return context_; }

   private:
    v8::Locker locker_;
    v8::Isolate::Scope isolate_scope_;
    v8::HandleScope handle_scope_;
    v8::Local<v8::Context> context_;
    v8::Context::Scope context_scope_;
  };

  v8::Isolate* isolate() const { return isolate_; }
  v8::Local<v8::Context> context() const;
  bool alive() const { return setup_ != nullptr && !stopped_; }
  int exit_code() const { return exit_code_; }

  // Evaluate a chunk of JS (script or module syntax). Waits for top-level
  // await / imports to finish. If await_result is true and the completion
  // value is a promise, waits for it as well.
  Outcome Run(const std::string& code, const std::string& filename, bool await_result);

  // Call fn with receiver and args (inside a node::CallbackScope).
  Outcome Call(v8::Local<v8::Value> fn, v8::Local<v8::Value> recv,
               std::vector<v8::Local<v8::Value>>& args, bool await_result = false);
  Outcome GetProperty(v8::Local<v8::Value> obj, v8::Local<v8::Value> key);
  Outcome SetProperty(v8::Local<v8::Value> obj, v8::Local<v8::Value> key,
                      v8::Local<v8::Value> value);
  Outcome HasProperty(v8::Local<v8::Value> obj, v8::Local<v8::Value> key);
  // Call bridge helper `name` (see bootstrap.js) with args.
  Outcome CallHelper(const char* name, std::vector<v8::Local<v8::Value>> args,
                     bool await_result = false);
  // await a promise (or pass a non-promise through).
  Outcome Await(v8::Local<v8::Value> value);
  // Run the event loop until it has no more work (timers, I/O, ...).
  // Unlike node::SpinEventLoop it does not emit 'beforeExit'/'exit'.
  Outcome SpinEventLoop();

  v8::Local<v8::Object> global() const;
  v8::Local<v8::String> Str(const std::string& s) const;

  // node.exe's exit sequence (node::SpinEventLoop): run the loop dry, emit
  // 'beforeExit' (re-spinning while it schedules work), then 'exit'. The drain
  // is cut short with node::Stop() after `opt.timeout`. Idempotent; leaves the
  // instance stopped (not alive) but not yet disposed.
  const ShutdownInfo& Drain(const ShutdownOptions& opt);
  bool draining() const { return draining_; }
  const ShutdownInfo& shutdown_info() const { return info_; }
  // Ask a running drain (or any run) to stop as soon as possible (thread-safe w.r.t. V8).
  void RequestStop();

  // Drain (if not drained yet), then clean up and dispose the environment, isolate
  // and loop. Safe to call twice.
  void Close();

 private:
  NodeInstance() = default;
  template <typename F>
  Outcome Invoke(F&& fn);
  Outcome WaitForSettled(v8::Local<v8::Promise> promise);
  Outcome UnpackSettled(v8::Local<v8::Value> settled);
  Outcome CheckUncaught(Outcome outcome);
  void DrainMicrotasks();

  std::unique_ptr<node::CommonEnvironmentSetup> setup_;
  v8::Isolate* isolate_ = nullptr;
  node::Environment* env_ = nullptr;
  v8::Global<v8::Object> bridge_;
  bool stopped_ = false;
  bool drained_ = false;
  bool draining_ = false;
  int exit_code_ = 0;
  ShutdownInfo info_;
};

}  // namespace nodebridge

#endif  // NODEWRAPPER_H
