import nodebridge

env = nodebridge.run_js("""
var a = 123;
var b = "hello";
function test(x){ return x * 2; }
var obj = {x:1, y:2};
""")

print(env.keys())   # dict_keys(['a', 'b', 'test', 'obj', ...])
print(env["a"])     # 123.0
print(env["b"])     # "hello"
print(type(env["test"]))  # <class 'nodebridge.NodeObject'>