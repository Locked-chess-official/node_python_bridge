// nodewrapper.cc
#include "nodewrapper.h"
#include "libplatform/libplatform.h"
#include <v8.h>
#include <iostream>
#include <mutex>
#include <cassert>

// ---------------- NodeObjectHandle ----------------
// If this is already declared in your header, remove duplication.
// This simple wrapper holds a v8::Global<v8::Value> and the isolate pointer.
NodeObjectHandle::NodeObjectHandle(v8::Isolate* iso, v8::Local<v8::Value> val)
    : isolate(iso) {
    value.Reset(isolate, val);
}
v8::Local<v8::Value> NodeObjectHandle::Get() {
    if (!isolate) return v8::Local<v8::Value>();
    return value.Get(isolate);
}
NodeObjectHandle::~NodeObjectHandle() {
    value.Reset();
}

// ---------------- NodeBridge ----------------

NodeBridge::NodeBridge()
    : isolate_(nullptr),
      next_handle_(1),
      array_buffer_allocator_(nullptr),
      platform_(nullptr),
      v8_initialized_(false)
{
    // ctor intentionally does not initialize V8/isolate.
}

NodeBridge::~NodeBridge() {
    // Ensure thread-safety on destroy if multiple threads might access (simple guard).
    std::lock_guard<std::mutex> lk(init_mutex_);

    // Release all JS handles first (Global handles should be removed while isolate still alive)
    handles_.clear();

    // Dispose isolate if created
    if (isolate_) {
        // Must enter isolate to dispose safely? Dispose can be called directly per V8 docs.
        isolate_->Dispose();
        isolate_ = nullptr;
    }

    // Dispose V8 and shutdown platform only if we initialized them
    if (v8_initialized_) {
        v8::V8::Dispose();
        platform_.reset();
        v8_initialized_ = false;
    }

    // release platform and allocator after shutdown
    platform_.reset();
    array_buffer_allocator_.reset();
}

bool NodeBridge::InitializeIfNeeded() {
    std::lock_guard<std::mutex> lk(init_mutex_);

    if (isolate_) return true; // already initialized (isolate created)

    // Initialize platform and V8 once per process (but stored per-instance here).
    if (!v8_initialized_) {
        // Create platform and keep it alive in platform_ member.
        platform_ = v8::platform::NewDefaultPlatform();
        if (!platform_) {
            std::cerr << "Failed to create V8 platform" << std::endl;
            return false;
        }
        v8::V8::InitializePlatform(platform_.get());
        v8::V8::Initialize();
        v8_initialized_ = true;
    }

    // Create allocator and keep it alive as member
    array_buffer_allocator_.reset(v8::ArrayBuffer::Allocator::NewDefaultAllocator());
    if (!array_buffer_allocator_) {
        std::cerr << "Failed to create ArrayBuffer::Allocator" << std::endl;
        return false;
    }

    // Create isolate
    v8::Isolate::CreateParams create_params;
    create_params.array_buffer_allocator = array_buffer_allocator_.get();

    isolate_ = v8::Isolate::New(create_params);
    if (!isolate_) {
        std::cerr << "Failed to create V8 isolate" << std::endl;
        array_buffer_allocator_.reset();
        return false;
    }

    // Create a context inside the isolate
    {
        v8::Isolate::Scope isolate_scope(isolate_);
        v8::HandleScope handle_scope(isolate_);

        v8::Local<v8::ObjectTemplate> global = v8::ObjectTemplate::New(isolate_);
        v8::Local<v8::Context> ctx = v8::Context::New(isolate_, nullptr, global);
        context_.Reset(isolate_, ctx);
    }

    return true;
}

v8::Isolate* NodeBridge::GetIsolate() {
    return isolate_;
}

v8::Local<v8::Context> NodeBridge::GetContext() {
    if (!isolate_) return v8::Local<v8::Context>();
    return context_.Get(isolate_);
}

v8::Local<v8::Value> NodeBridge::RunScript(const std::string& code) {
    if (!InitializeIfNeeded()) {
        std::cerr << "InitializeIfNeeded failed in RunScript" << std::endl;
        return v8::Local<v8::Value>();
    }
    if (!isolate_) return v8::Local<v8::Value>();

    // Enter isolate + handle + context scopes
    v8::Isolate::Scope isolate_scope(isolate_);
    v8::HandleScope handle_scope(isolate_);
    v8::Local<v8::Context> ctx = context_.Get(isolate_);
    if (ctx.IsEmpty()) return v8::Local<v8::Value>();
    v8::Context::Scope context_scope(ctx);

    v8::TryCatch trycatch(isolate_);

    v8::Local<v8::String> src;
    if (!v8::String::NewFromUtf8(isolate_, code.c_str(), v8::NewStringType::kNormal).ToLocal(&src)) {
        v8::String::Utf8Value err(isolate_, trycatch.Exception());
        std::cerr << "[JS String Error] " << ((*err) ? *err : "unknown") << std::endl;
        return v8::Local<v8::Value>();
    }

    v8::Local<v8::Script> script;
    if (!v8::Script::Compile(ctx, src).ToLocal(&script)) {
        v8::String::Utf8Value err(isolate_, trycatch.Exception());
        std::cerr << "[JS Compile Error] " << ((*err) ? *err : "unknown") << std::endl;
        return v8::Local<v8::Value>();
    }

    v8::Local<v8::Value> result;
    if (!script->Run(ctx).ToLocal(&result)) {
        v8::String::Utf8Value err(isolate_, trycatch.Exception());
        std::cerr << "[JS Runtime Error] " << ((*err) ? *err : "unknown") << std::endl;
        return v8::Local<v8::Value>();
    }

    return result;
}

v8::Local<v8::Value> NodeBridge::GetGlobalProperty(const std::string& name) {
    if (!InitializeIfNeeded()) return v8::Local<v8::Value>();
    if (!isolate_) return v8::Local<v8::Value>();

    v8::Isolate::Scope isolate_scope(isolate_);
    v8::HandleScope handle_scope(isolate_);
    v8::Local<v8::Context> ctx = context_.Get(isolate_);
    if (ctx.IsEmpty()) return v8::Local<v8::Value>();
    v8::Context::Scope context_scope(ctx);

    v8::Local<v8::String> key;
    if (!v8::String::NewFromUtf8(isolate_, name.c_str(), v8::NewStringType::kNormal).ToLocal(&key))
        return v8::Local<v8::Value>();

    v8::Local<v8::Object> global = ctx->Global();
    v8::Local<v8::Value> val;
    if (!global->Get(ctx, key).ToLocal(&val))
        return v8::Local<v8::Value>();
    return val;
}

node_handle_t NodeBridge::RegisterObject(v8::Local<v8::Value> obj) {
    if (obj.IsEmpty()) return 0;
    if (!InitializeIfNeeded()) return 0;
    if (!isolate_) return 0;

    node_handle_t h = next_handle_++;

    while (handles_.find(h) != handles_.end()) {
        h = next_handle_++;
    }

    handles_[h] = std::make_unique<NodeObjectHandle>(isolate_, obj);
    return h;
}

v8::Local<v8::Value> NodeBridge::GetObject(node_handle_t h) {
    if (!InitializeIfNeeded()) return v8::Local<v8::Value>();
    if (!isolate_) return v8::Local<v8::Value>();

    auto it = handles_.find(h);
    if (it == handles_.end()) return v8::Local<v8::Value>();

    v8::HandleScope hs(isolate_);
    return it->second->Get();
}

void NodeBridge::ReleaseObject(node_handle_t h) {
    auto it = handles_.find(h);
    if (it != handles_.end()) {
        handles_.erase(it);
    }
}

bool NodeBridge::ValueToString(v8::Local<v8::Value> value, std::string& out) {
    if (value.IsEmpty()) return false;
    if (!InitializeIfNeeded()) return false;
    if (!isolate_) return false;

    v8::Isolate::Scope isolate_scope(isolate_);
    v8::HandleScope hs(isolate_);
    v8::Local<v8::Context> ctx = context_.Get(isolate_);
    if (ctx.IsEmpty()) return false;
    v8::Context::Scope cs(ctx);

    v8::Local<v8::String> str;
    if (!value->ToString(ctx).ToLocal(&str)) return false;
    v8::String::Utf8Value utf8(isolate_, str);
    if (*utf8) {
        out.assign(*utf8, utf8.length());
        return true;
    }
    return false;
}

bool NodeBridge::ValueToNumber(v8::Local<v8::Value> value, double& out) {
    if (value.IsEmpty()) return false;
    if (!InitializeIfNeeded()) return false;
    if (!isolate_) return false;

    v8::Isolate::Scope isolate_scope(isolate_);
    v8::HandleScope hs(isolate_);
    v8::Local<v8::Context> ctx = context_.Get(isolate_);
    if (ctx.IsEmpty()) return false;
    v8::Context::Scope cs(ctx);

    v8::Maybe<double> maybe = value->NumberValue(ctx);
    if (maybe.IsJust()) {
        out = maybe.FromJust();
        return true;
    }
    return false;
}
