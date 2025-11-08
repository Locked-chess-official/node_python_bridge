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
#include <mutex>

using node_handle_t = long;

struct NodeObjectHandle {
    NodeObjectHandle(v8::Isolate* iso, v8::Local<v8::Value> val);
    ~NodeObjectHandle();
    v8::Local<v8::Value> Get();
    v8::Isolate* isolate;
    v8::Global<v8::Value> value;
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
    v8::Isolate* GetIsolate();

    v8::Local<v8::Context> GetContext();

    bool InitializeIfNeeded();

private:
    v8::Isolate* isolate_;
    v8::Global<v8::Context> context_;
    std::unique_ptr<v8::ArrayBuffer::Allocator> array_buffer_allocator_;
    std::unordered_map<node_handle_t, std::unique_ptr<NodeObjectHandle>> handles_;
    node_handle_t next_handle_;
    uv_loop_t* loop_;
    std::unique_ptr<v8::Platform> platform_;
    std::mutex init_mutex_;
    bool v8_initialized_;
};


#endif // NODEWRAPPER_H
