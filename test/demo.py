# demo.py
class Counter:
    def __init__(self, start=1):
        self.v = start
    def inc(self, n=1):
        self.v += n
        return self.v

def add(a, b):
    return a + b

PI = 3.14159

SYM = "my_symbol"
__js_symbol__ = "demo_module_symbol"  # Module level marker
