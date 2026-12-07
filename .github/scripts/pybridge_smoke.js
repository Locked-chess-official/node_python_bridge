// Node -> Python smoke test: C extension modules must load inside the embedded
// interpreter (needs libpython promoted to RTLD_GLOBAL on Linux).
const path = require('path');
const bridge = require('bindings')({ bindings: 'pybridge', module_root: path.join(__dirname, '..', '..') });
const r = bridge.runPython([
  'import sys, math, json, decimal, ctypes',
  'ver = sys.version.split()[0]',
  'root = math.sqrt(16)',
  'third = str(decimal.Decimal(1) / 3)',
].join('\n'));
console.log('python', r.ver, 'sqrt', r.root, 'decimal', r.third);
if (r.root !== 4 || !r.third.startsWith('0.333')) process.exit(1);
console.log('PYBRIDGE SMOKE OK');
