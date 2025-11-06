#pragma once

#ifndef NODEWRAPPER_H
#define NODEWRAPPER_H

#include <node.h>
#include <node_object_wrap.h>
#include <v8.h>
#include <string>
#include <unordered_map>
#include <memory>
#include <uv.h>

using node_handle_t = long;

struct NodeObjectHandle {
    v8::Persistent<v8::Value> handle;
    v8::Isolate* isolate;
    
    NodeObjectHandle(v8::Isolate* iso, v8::Local<v8::Value> obj) 
        : isolate(iso) {
        handle.Reset(iso, obj);
    }
    
    ~NodeObjectHandle() {
        handle.Reset();
    }
    
    NodeObjectHandle(const NodeObjectHandle&) = delete;
    NodeObjectHandle& operator=(const NodeObjectHandle&) = delete;
    NodeObjectHandle(NodeObjectHandle&& other) noexcept 
        : isolate(other.isolate) {
        handle.Reset(other.isolate, other.handle);
        other.handle.Reset();
        other.isolate = nullptr;
    }
    
    v8::Local<v8::Value> Get() {
        return handle.Get(isolate);
    }
};

class NodeBridge {
public:
    NodeBridge();
    ~NodeBridge();

    // initialize V8 and create context
    bool Initialize(const std::string& script_path);

    // run JavaScript code from string, return result
    v8::Local<v8::Value> RunScript(const std::string& code);

    // get global property by name
    v8::Local<v8::Value> GetGlobalProperty(const std::string& name);

    // register V8 object and return handle
    node_handle_t RegisterObject(v8::Local<v8::Value> obj);

    // get V8 object from handle
    v8::Local<v8::Value> GetObject(node_handle_t h);

    // release object handle
    void ReleaseObject(node_handle_t h);

    // make V8 value to string
    bool ValueToString(v8::Local<v8::Value> value, std::string& out);

    // make V8 value to number
    bool ValueToNumber(v8::Local<v8::Value> value, double& out);

    // make C++ string to V8 value
    v8::Isolate* GetIsolate() { return isolate_; }

private:
    v8::Isolate* isolate_;
    v8::Global<v8::Context> context_;
    std::unique_ptr<node::ArrayBufferAllocator> array_buffer_allocator_;
    std::unordered_map<node_handle_t, std::unique_ptr<NodeObjectHandle>> handles_;
    node_handle_t next_handle_;
    uv_loop_t* loop_;
};


#endif // NODEWRAPPER_H
