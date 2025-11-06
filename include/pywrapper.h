#pragma once

#ifndef PYWRAPPER_H
#define PYWRAPPER_H

#include <Python.h>
#include <string>
#include <unordered_map>
#include <memory>

/*
  一个非常小的 CPython 封装，负责初始化 Python、执行代码、
  将 PyObject 转换为基本 C++/JSON-like 类型（示例），以及管理 object handles。
*/

using py_handle_t = long; // 简单 handle 类型

struct PyObjectHandle {
    PyObject* obj;
    PyObjectHandle(PyObject* o=nullptr) : obj(o) {
        if (obj) Py_INCREF(obj);
    }
    ~PyObjectHandle() {
        if (obj) Py_DECREF(obj);
    }
    PyObjectHandle(const PyObjectHandle&) = delete;
    PyObjectHandle& operator=(const PyObjectHandle&) = delete;
    PyObjectHandle(PyObjectHandle&& other) noexcept : obj(other.obj) { other.obj = nullptr; }
};

class PyBridge {
public:
    PyBridge();
    ~PyBridge();

    // 执行代码，返回局部命名空间 dict (new ref)
    PyObject* run_code_get_locals(const std::string& code, const std::string& filename="");

    // 从模块/locals 中获取所有顶级名字 => 返回字典对象（new ref）
    PyObject* get_top_level_objects(PyObject* locals_dict);

    // 把 pyobj 注册为 handle 并返回 handle id（并增引用）
    py_handle_t register_object(PyObject* pyobj);

    // 根据 handle 获取 PyObject*（借用引用）
    PyObject* get_object(py_handle_t h);

    // 释放 handle（释放引用）
    void release_object(py_handle_t h);

    // helper: 把 PyObject* 转成 JSON-like strings / types （用于基本类型）
    bool py_to_basic(PyObject* obj, /*out*/ std::string& out); // 把基本类型序列化为 JSON string（示例）
private:
    std::unordered_map<py_handle_t, std::unique_ptr<PyObjectHandle>> handles_;
    py_handle_t next_handle_;
};

#endif // PYWRAPPER_H
