#include "nodewrapper.h"
#include <iostream>
#include <fstream>
#include <sstream>

NodeBridge::NodeBridge()
    : isolate_(v8::Isolate::GetCurrent()),
      context_(),
      array_buffer_allocator_(nullptr),
      next_handle_(1),
      loop_(uv_default_loop()) {
    if (isolate_) {
        // capture current context if any
        v8::Local<v8::Context> ctx = isolate_->GetCurrentContext();
        if (!ctx.IsEmpty()) {
            context_.Reset(isolate_, ctx);
        }
    }
}

NodeBridge::~NodeBridge() {
    // release persistent handles
    handles_.clear();
    if (!context_.IsEmpty()) {
        context_.Reset();
    }
}

bool NodeBridge::Initialize(const std::string& script_path) {
    if (!isolate_) return false;

    if (context_.IsEmpty()) {
        // try to get current context again
        v8::Local<v8::Context> ctx = isolate_->GetCurrentContext();
        if (ctx.IsEmpty()) return false;
        context_.Reset(isolate_, ctx);
    }

    if (!script_path.empty()) {
        std::ifstream ifs(script_path);
        if (!ifs) return false;
        std::stringstream ss;
        ss << ifs.rdbuf();
        v8::Local<v8::Value> res = RunScript(ss.str());
        return !res.IsEmpty();
    }

    return true;
}

v8::Local<v8::Value> NodeBridge::RunScript(const std::string& code) {
    if (!isolate_) return v8::Local<v8::Value>();
    v8::HandleScope hs(isolate_);
    v8::Local<v8::Context> ctx = context_.Get(isolate_);
    if (ctx.IsEmpty()) return v8::Local<v8::Value>();
    v8::Context::Scope cs(ctx);

    v8::MaybeLocal<v8::String> src = v8::String::NewFromUtf8(isolate_, code.c_str(), v8::NewStringType::kNormal);
    v8::Local<v8::String> srcLocal;
    if (!src.ToLocal(&srcLocal)) return v8::Local<v8::Value>();

    v8::MaybeLocal<v8::Script> maybe_script = v8::Script::Compile(ctx, srcLocal);
    v8::Local<v8::Script> script;
    if (!maybe_script.ToLocal(&script)) return v8::Local<v8::Value>();

    v8::MaybeLocal<v8::Value> maybe_result = script->Run(ctx);
    v8::Local<v8::Value> result;
    if (!maybe_result.ToLocal(&result)) return v8::Local<v8::Value>();
    return result;
}

v8::Local<v8::Value> NodeBridge::GetGlobalProperty(const std::string& name) {
    if (!isolate_) return v8::Local<v8::Value>();
    v8::HandleScope hs(isolate_);
    v8::Local<v8::Context> ctx = context_.Get(isolate_);
    if (ctx.IsEmpty()) return v8::Local<v8::Value>();
    v8::Context::Scope cs(ctx);

    v8::Local<v8::String> key;
    if (!v8::String::NewFromUtf8(isolate_, name.c_str(), v8::NewStringType::kNormal).ToLocal(&key)) {
        return v8::Local<v8::Value>();
    }

    v8::Local<v8::Object> global = ctx->Global();
    v8::MaybeLocal<v8::Value> maybe_val = global->Get(ctx, key);
    v8::Local<v8::Value> val;
    if (!maybe_val.ToLocal(&val)) return v8::Local<v8::Value>();
    return val;
}

node_handle_t NodeBridge::RegisterObject(v8::Local<v8::Value> obj) {
    if (obj.IsEmpty() || !isolate_) return 0;
    node_handle_t h = next_handle_++;
    handles_[h] = std::make_unique<NodeObjectHandle>(isolate_, obj);
    return h;
}

v8::Local<v8::Value> NodeBridge::GetObject(node_handle_t h) {
    if (!isolate_) return v8::Local<v8::Value>();
    auto it = handles_.find(h);
    if (it == handles_.end()) return v8::Local<v8::Value>();
    v8::HandleScope hs(isolate_);
    return it->second->Get();
}

void NodeBridge::ReleaseObject(node_handle_t h) {
    handles_.erase(h);
}

bool NodeBridge::ValueToString(v8::Local<v8::Value> value, std::string& out) {
    if (value.IsEmpty() || !isolate_) return false;
    v8::HandleScope hs(isolate_);
    v8::Local<v8::Context> ctx = context_.Get(isolate_);
    if (ctx.IsEmpty()) return false;
    v8::Context::Scope cs(ctx);

    v8::Local<v8::String> str;
    v8::MaybeLocal<v8::String> maybe = value->ToString(ctx);
    if (!maybe.ToLocal(&str)) return false;
    v8::String::Utf8Value utf8(isolate_, str);
    if (*utf8) {
        out = *utf8;
        return true;
    }
    return false;
}

bool NodeBridge::ValueToNumber(v8::Local<v8::Value> value, double& out) {
    if (value.IsEmpty() || !isolate_) return false;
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