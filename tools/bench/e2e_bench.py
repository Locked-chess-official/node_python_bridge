import sys, time
sys.path.insert(0, sys.argv[1])
import nodebridge as nb
i = nb.NodeInterpreter()
o = i.run("({a: 1, f(x){return x+1}})")
f = o['f']
def bench(fn, n=100000):
    best = 1e9
    for _ in range(7):
        t = time.perf_counter()
        for _ in range(n): fn()
        best = min(best, (time.perf_counter()-t)/n*1e9)
    return best
print("%-12s o['a'] %6.0f ns | f(1) %6.0f ns | i.closed %5.0f ns | repr(o) %6.0f ns" % (
  sys.argv[2], bench(lambda: o['a']), bench(lambda: f(1)), bench(lambda: i.closed, 1000000), bench(lambda: repr(o), 20000)))
