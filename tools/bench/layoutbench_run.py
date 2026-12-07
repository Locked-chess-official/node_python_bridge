import sys, time, lb
oh, ot = lb.mk(0), lb.mk(1)
N = 200_000_000
def t(mode):
    best = 1e9
    for _ in range(5):
        a = time.perf_counter(); lb.run(oh, ot, N, mode); best = min(best, time.perf_counter() - a)
    return best / N * 1e9
# mode 1 (runtime offset) reads from the HEAD-type object: offset == sizeof(PyObject)==16 == aligned __basicsize__
names = ["PyObject_HEAD fixed offset", "runtime __basicsize__ offset", "PyObject_GetTypeData", "cached GetTypeData offset"]
print(sys.version.split()[0])
for m in range(4): print(f"  {names[m]:32s} {t(m):6.2f} ns/access")
