// Micro-benchmark: cost of reaching per-instance data under the 4 layout strategies.
#define Py_LIMITED_API 0x030C0000
#include <Python.h>
#include <stddef.h>
typedef struct { void* a; void* b; long x; } Data;
typedef struct { PyObject_HEAD Data d; } HeadObj;
static Py_ssize_t g_rt_off;      // runtime object.__basicsize__ offset
static Py_ssize_t g_cached_off;  // offset measured once via PyObject_GetTypeData
static PyTypeObject *T_head, *T_td;

static inline Data* acc_head(PyObject* o)   { return &((HeadObj*)o)->d; }
static inline Data* acc_rt(PyObject* o)     { return (Data*)((char*)o + g_rt_off); }
static inline Data* acc_td(PyObject* o)     { return (Data*)PyObject_GetTypeData(o, Py_TYPE(o)); }
static inline Data* acc_cached(PyObject* o) { return (Data*)((char*)o + g_cached_off); }

static PyObject* run(PyObject* self, PyObject* args) {
  PyObject *oh, *ot; long n; int mode;
  if (!PyArg_ParseTuple(args, "OOli", &oh, &ot, &n, &mode)) return NULL;
  long s = 0;
  switch (mode) {
    case 0: for (long i = 0; i < n; ++i) { Data* d = acc_head(oh);   d->x += i; s += d->x; } break;
    case 1: for (long i = 0; i < n; ++i) { Data* d = acc_rt(oh);     d->x += i; s += d->x; } break;  // offset valid for T_head layout? see below
    case 2: for (long i = 0; i < n; ++i) { Data* d = acc_td(ot);     d->x += i; s += d->x; } break;
    case 3: for (long i = 0; i < n; ++i) { Data* d = acc_cached(ot); d->x += i; s += d->x; } break;
  }
  return PyLong_FromLong(s);
}
static PyObject* mk(PyObject* self, PyObject* arg) { // mk(0)=HEAD type instance, mk(1)=typedata instance
  PyTypeObject* t = PyLong_AsLong(arg) ? T_td : T_head;
  PyObject* o = PyType_GenericAlloc(t, 0);
  if (o && t == T_td && !g_cached_off) g_cached_off = (char*)PyObject_GetTypeData(o, t) - (char*)o;
  return o;
}
static PyMethodDef M[] = {{"run", run, METH_VARARGS, 0}, {"mk", mk, METH_O, 0}, {0}};
static int exec_(PyObject* m) {
  PyObject* bs = PyObject_GetAttrString((PyObject*)&PyBaseObject_Type, "__basicsize__");
  Py_ssize_t n = PyLong_AsSsize_t(bs); Py_DECREF(bs);
  g_rt_off = (n + 15) / 16 * 16;
  PyType_Slot none[] = {{0, 0}};
  PyType_Spec sh = {"lb.Head", (int)sizeof(HeadObj), 0, Py_TPFLAGS_DEFAULT, none};
  PyType_Spec st = {"lb.TD", -(int)sizeof(Data), 0, Py_TPFLAGS_DEFAULT, none};
  T_head = (PyTypeObject*)PyType_FromSpec(&sh);
  T_td = (PyTypeObject*)PyType_FromSpec(&st);
  return (T_head && T_td) ? 0 : -1;
}
static PyModuleDef_Slot S[] = {{Py_mod_exec, exec_}, {0, 0}};
static PyModuleDef D = {PyModuleDef_HEAD_INIT, "lb", 0, 0, M, S};
PyMODINIT_FUNC PyInit_lb(void) { return PyModuleDef_Init(&D); }
