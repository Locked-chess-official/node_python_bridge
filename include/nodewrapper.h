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

using node_handle_t = long; // 简单 handle 类型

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

    // 初始化 Node.js 环境
    bool Initialize(const std::string& script_path);

    // 执行 JavaScript 代码
    v8::Local<v8::Value> RunScript(const std::string& code);

    // 从全局对象获取属性
    v8::Local<v8::Value> GetGlobalProperty(const std::string& name);

    // 注册 Node.js 对象并返回 handle
    node_handle_t RegisterObject(v8::Local<v8::Value> obj);

    // 根据 handle 获取对象
    v8::Local<v8::Value> GetObject(node_handle_t h);

    // 释放 handle
    void ReleaseObject(node_handle_t h);

    // 将 V8 值转换为 C++ 字符串
    bool ValueToString(v8::Local<v8::Value> value, std::string& out);

    // 将 V8 值转换为 C++ 数字
    bool ValueToNumber(v8::Local<v8::Value> value, double& out);

    // 获取 V8 Isolate 实例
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
