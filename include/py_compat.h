/* py_compat.h -- version compatibility for the CPython C API used by this project
 * (python_requires >= 3.10 ... 3.15, GIL and free-threaded builds).
 *
 * Include after <Python.h>. Where a function was renamed or made public in a later version,
 * this header maps one name to the right one for the version being compiled:
 *
 *   Function                              Resolution
 *   ------------------------------------  ----------------------------------------------------
 *   Py_IsFinalizing()       public 3.13+  3.13+: Py_IsFinalizing.
 *                                         < 3.13: the private _Py_IsFinalizing, declared in
 *                                         include/cpython/pylifecycle.h (included by Python.h
 *                                         outside the Limited API).
 *   PyThreadState_GetUnchecked()  3.13+   3.13+: PyThreadState_GetUnchecked.
 *                                         < 3.13: _PyThreadState_UncheckedGet.
 *   nb_PyThreadState_GetThisThread()      The calling thread's thread state, attached or not
 *                                         (NULL if it has none). 3.12+ made the current
 *                                         thread state thread-local, so the unchecked getter
 *                                         is per thread. On 3.10/3.11 it is one process-wide
 *                                         pointer to the thread state that holds the GIL, so
 *                                         it can belong to another thread: the result is only
 *                                         returned if its thread_id is the caller's.
 *   PEP 788 interpreter views     3.15+   users guard their code with NB_HAVE_PEP788.
 *
 * Already guarded at their use sites (the slot or feature only exists on newer versions):
 *   Py_mod_multiple_interpreters / Py_MOD_MULTIPLE_INTERPRETERS_NOT_SUPPORTED   3.12+
 *   Py_mod_gil / Py_MOD_GIL_NOT_USED                                      3.13+
 *   PyList_GetItemRef                                                     3.13+
 *
 * Present since <= 3.10 in the full API: PyInterpreterState_Get (3.9),
 * PyThreadState_GetInterpreter (3.9), PyModule_AddObjectRef (3.10).
 *
 * Limited API (pybridge, Py_LIMITED_API=0x030A0000 / abi3t 0x030F0000): the private functions
 * above are not declared there, so the shims refuse to be used. pybridge uses only Limited
 * API functions of 3.10 (PyErr_GetRaisedException 3.12+ is guarded by the Py_LIMITED_API
 * level).
 */
#ifndef NODEBRIDGE_PY_COMPAT_H
#define NODEBRIDGE_PY_COMPAT_H

#include <Python.h>

#if defined(Py_LIMITED_API)
#define NB_PY_PRIVATE_API_AVAILABLE 0
#else
#define NB_PY_PRIVATE_API_AVAILABLE 1
#endif

/* --- Py_IsFinalizing ------------------------------------------------------------------- */
#if PY_VERSION_HEX >= 0x030D0000
static inline int nb_Py_IsFinalizing(void) { return Py_IsFinalizing(); }
#elif NB_PY_PRIVATE_API_AVAILABLE
static inline int nb_Py_IsFinalizing(void) { return _Py_IsFinalizing(); }
#else
#define nb_Py_IsFinalizing() nb_Py_IsFinalizing__not_available_in_limited_api()
#endif

/* --- PyThreadState_GetUnchecked -------------------------------------------------------- */
#if PY_VERSION_HEX >= 0x030D0000
static inline PyThreadState* nb_PyThreadState_GetUnchecked(void) {
  return PyThreadState_GetUnchecked();
}
#elif NB_PY_PRIVATE_API_AVAILABLE
static inline PyThreadState* nb_PyThreadState_GetUnchecked(void) {
  return _PyThreadState_UncheckedGet();
}
#else
#define nb_PyThreadState_GetUnchecked() nb_PyThreadState_GetUnchecked__not_available_in_limited_api()
#endif

/* --- the calling thread's own thread state --------------------------------------------- */
static inline PyThreadState* nb_PyThreadState_GetThisThread(void) {
  PyThreadState* ts = nb_PyThreadState_GetUnchecked();
#if PY_VERSION_HEX < 0x030C0000
  if (ts && ts->thread_id != PyThread_get_thread_ident()) return nullptr;
#endif
  return ts;
}

/* --- PEP 788 ----------------------------------------------------------------------------- */
#if PY_VERSION_HEX >= 0x030F0000
#define NB_HAVE_PEP788 1
#else
#define NB_HAVE_PEP788 0
#endif

#endif /* NODEBRIDGE_PY_COMPAT_H */