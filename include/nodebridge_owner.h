/* nodebridge_owner.h -- C ABI shared by the nodebridge Python extension (Python -> Node.js)
 * and the pybridge Node.js addon (Node.js -> Python).
 *
 * When nodebridge creates a Node.js environment it records which Python interpreter owns it:
 * a nodebridge_owner is published on the environment's global object under
 * Symbol.for(NODEBRIDGE_OWNER_SYMBOL) as a read-only, non-configurable BigInt holding the
 * record's address (a plain v8::External is not readable through Node-API).
 *
 * Trust: the BigInt is only a lookup key. pybridge never dereferences it directly; it passes
 * it to nodebridge_owner_acquire() (exported by the loaded nodebridge extension module), which
 * returns the record with a reference held only if the address is a live record in nodebridge's
 * process-wide registry. The reference keeps the record valid until nodebridge_owner_release().
 * A forged or stale value is rejected.
 *
 * pybridge then attaches to Python only through attach()/detach(), so a JS -> Python callback
 * always lands in the owning (sub)interpreter, on whatever thread it runs:
 *   - on the thread currently running the environment it re-attaches that thread's own thread
 *     state (saved when nodebridge released the GIL to run JS), or uses it directly if it is
 *     still attached;
 *   - on any other thread (libuv threadpool, worker threads) it attaches a temporary thread
 *     state of the owning interpreter (PEP 788 PyThreadState_EnsureFromView on 3.15+).
 * Every successful attach() counts as an in-flight callback of the owning interpreter. When
 * that interpreter exits (nodebridge's atexit hook / module free) nodebridge marks it closed,
 * waits -- detached from Python -- until no callback is in flight, then runs the close hooks
 * (with the interpreter alive and attached) so pybridge can release the Python objects it
 * holds. From then on attach() fails (-1) and the caller must not touch Python at all.
 *
 * Fields are only ever appended (bump NODEBRIDGE_OWNER_VERSION); readers check the version.
 */
#ifndef NODEBRIDGE_OWNER_H
#define NODEBRIDGE_OWNER_H

#include <stdint.h>

#define NODEBRIDGE_OWNER_SYMBOL "nodebridge.owner"
#define NODEBRIDGE_OWNER_MAGIC 0x4E424F57u /* 'NBOW' */
#define NODEBRIDGE_OWNER_VERSION 2u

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
  void* interp;     /* PyInterpreterState* of the owning interpreter */
  /* Attach the calling thread (any thread) to the owning interpreter. Returns 0 and a token
   * for detach(), or -1 if the interpreter is closed. Nests. */
  int (*attach)(nodebridge_owner* self, void** token);
  /* Undo the matching attach() (same thread, LIFO). */
  void (*detach)(nodebridge_owner* self, void* token);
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