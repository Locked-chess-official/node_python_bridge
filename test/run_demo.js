const path = require('path');
const bridge = require('bindings')('pybridge');

const fs = require('fs');
const code = fs.readFileSync(path.join(__dirname,'demo.py'),'utf8');

const exported = bridge.runPython(code);

console.log("Exported keys:", Object.keys(exported));
console.log("PI:", exported.PI); // number
console.log("add(2,3):", exported.add.call(2,3)); // function proxy
const Counter = exported.Counter; // proxy for class -> calling it returns instance proxy (in our design, calling the class proxy returns instance proxy)
const c = Counter.call(11); // create instance with arg 10
const incFn = c.get('inc');
console.log("c.inc(5) ->", incFn.call(5));
c.release();
Counter.release();
