/* nodebridge_owner.h -- C ABI shared by the nodebridge Python extension (Python -> Node.js)
 * and the pybridge Node.js addon (Node.js -> Python).
 *
 * When nodebridge creates a Node.js environment it publishes a nodebridge_owner record on the
 * environment's global object under Symbol.for(NODEBRIDGE_OWNER_SYMBOL) as a read-only,
 * non-configurable BigInt holding the record's address (a plain v8::External is not readable
 * through Node-API). nodebridge only runs in the main interpreter, so the owner is always the
 * main interpreter.
 *
 * Trust: the BigInt is only a lookup key. pybridge never dereferences it directly; it passes
 * it to nodebridge_owner_acquire() (exported by the loaded nodebridge extension module), which
 * returns the record with a reference held only if the address is a live record in nodebridge's
 * process-wide registry. The reference keeps the record valid until nodebridge_owner_release().
 * A forged or stale value is rejected.
 *
 * A JS -> Python callback attaches to Python itself with PyGILState_Ensure() / releases with
 * PyGILState_Release(), which target the main interpreter. Before attaching it calls
 * begin_callback(): that fails (-1) once the interpreter is closed, and otherwise counts the
 * callback as in flight; after releasing Python it calls end_callback(). When the interpreter
 * exits (nodebridge's atexit hook / module free) nodebridge marks it closed, waits -- detached
 * from Python -- until no callback is in flight, then runs the close hooks (with the
 * interpreter alive and attached) so pybridge can release the Python objects it holds. From
 * then on begin_callback() fails (-1) and the caller must not touch Python at all.
 *
 * Readers check the version (pybridge requires version >= NODEBRIDGE_OWNER_VERSION).
 * Version 3 removed the interpreter pointer and replaced attach()/detach() with
 * begin_callback()/end_callback(); the later fields kept their meaning.
 */
#ifndef NODEBRIDGE_OWNER_H
#define NODEBRIDGE_OWNER_H

#include <stdint.h>

#define NODEBRIDGE_OWNER_SYMBOL "nodebridge.owner"
#define NODEBRIDGE_OWNER_MAGIC 0x4E424F57u /* 'NBOW' */
#define NODEBRIDGE_OWNER_VERSION 3u

/* Exported (C linkage) by the nodebridge extension module. */
#define NODEBRIDGE_OWNER_ACQUIRE_NAME "nodebridge_owner_acquire"
#define NODEBRIDGE_OWNER_RELEASE_NAME "nodebridge_owner_release"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct nodebridge_owner nodebridge_owner;

/* Returns the live record at `address` with one reference added, or NULL. */
typedef nodebridge_owner* (*nodebridge_owner_acquire_fn)(uint64_t address);
/* Drops a reference returned by nodebridge_owner_acquire(). */
typedef void (*nodebridge_owner_release_fn)(nodebridge_owner* owner);

typedef void (*nodebridge_close_hook_fn)(void* data);

struct nodebridge_owner {
  uint32_t magic;   /* NODEBRIDGE_OWNER_MAGIC */
  uint32_t version; /* NODEBRIDGE_OWNER_VERSION */
  /* --- version 3: no interpreter pointer; attach()/detach() replaced by the two below --- */
  /* Start a callback (any thread): 0 and counted as in flight, or -1 if the owning
   * interpreter is closed (then Python must not be touched). Nests. The caller attaches to
   * Python with PyGILState_Ensure() afterwards and releases it before end_callback(). */
  int (*begin_callback)(nodebridge_owner* self);
  /* End a callback started by begin_callback() (same thread), after releasing Python. */
  void (*end_callback)(nodebridge_owner* self);
  /* Non-zero once the owning interpreter is closed. */
  int (*closed)(nodebridge_owner* self);
  /* --- version 2 --- */
  /* Run fn(data) once when the owning interpreter closes: attached to it, after every
   * in-flight callback has finished, before it is torn down. fn owns data from then on.
   * Returns 0, or -1 if the interpreter is already closed (fn will never run). */
  int (*add_close_hook)(nodebridge_owner* self, nodebridge_close_hook_fn fn, void* data);
  /* Unregister a hook. Returns 1 if it was removed (it will not run; the caller owns data
   * again), 0 if it is not registered (it already ran, and has returned). */
  int (*remove_close_hook)(nodebridge_owner* self, nodebridge_close_hook_fn fn, void* data);
};

#ifdef __cplusplus
}
#endif

#endif /* NODEBRIDGE_OWNER_H */