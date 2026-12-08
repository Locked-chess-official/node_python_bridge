// nodebridge bootstrap -- runs once per NodeInterpreter, inside that
// interpreter's own Node.js Environment (own isolate + context + event loop).
//
// It is compiled by the C++ side as a function body with parameters:
//   process   - the environment's process object
//   require   - builtin-only require handed out by node::LoadEnvironment
//   acorn     - vendored acorn parser (third_party/acorn)
//   walk      - vendored acorn-walk
//   options   - { base: <directory used to resolve relative/bare specifiers> }
// and returns the "bridge" object that C++ keeps a v8::Global to.
'use strict';

const vm = require('vm');
const path = require('path');
const util = require('util');
const { createRequire } = require('module');
const { pathToFileURL } = require('url');

const base = path.resolve(options.base || process.cwd());
const referrer = path.join(base, '[nodebridge]');
const importOption = vm.constants.USE_MAIN_CONTEXT_DEFAULT_LOADER;

// vm.constants.USE_MAIN_CONTEXT_DEFAULT_LOADER is what makes import() inside
// evaluated code use Node's real ESM loader. Node flags it as experimental;
// drop just that one warning so every interpreter doesn't print it.
{
  const emitWarning = process.emitWarning;
  process.emitWarning = function(warning, ...args) {
    const text = typeof warning === 'string' ? warning : warning?.message;
    if (typeof text === 'string' && text.includes('USE_MAIN_CONTEXT_DEFAULT_LOADER')) return;
    return Reflect.apply(emitWarning, this, [warning, ...args]);
  };
}

// CommonJS `require` for user code, resolving from the interpreter's base dir.
const userRequire = createRequire(referrer);
Object.defineProperty(globalThis, 'require', {
  value: userRequire, writable: true, configurable: true, enumerable: false,
});

// Uncaught exceptions (e.g. a throwing setTimeout callback, or an unhandled
// rejection in the default 'throw' mode) must not kill the host process.
// We queue them and the C++ side rethrows them into Python.
const uncaught = [];
// While the host is shutting down (Drain: node.exe-style exit sequence) nobody will
// rethrow into Python any more, so behave like node.exe: print the error to stderr and
// exit with code 1 -- unless the program installed its own 'uncaughtException' listener.
let shuttingDown = false;
function reportFatal(err) {
  let text;
  try { text = (err && err.stack) ? String(err.stack) : `Uncaught ${String(err)}`; } catch { text = 'Uncaught exception'; }
  try { process._rawDebug(text); } catch {}
}
process.on('uncaughtException', (err) => {
  if (!shuttingDown) { uncaught.push(err); return; }
  if (process.listenerCount('uncaughtException') > 1) return;  // handled by user code
  reportFatal(err);
  process.exit(1);
});

let counter = 0;
const identRe = /^[\p{ID_Start}$_][\p{ID_Continue}$\u200c\u200d]*$/u;

function runScript(source, filename) {
  return vm.runInThisContext(source, {
    filename,
    importModuleDynamically: importOption,   // makes import() work
  });
}

// Dynamic import resolved relative to the interpreter base directory.
const dynamicImport = runScript('(specifier) => import(specifier)', referrer);

// ---------------------------------------------------------------------------
// Source transformation.
//
// Code that only uses classic-script syntax is run unchanged with
// vm.runInThisContext, so `var`/`function`/`let`/`const` at top level all land
// in the one global scope shared by every run() of this interpreter.
//
// Code that uses module syntax (static `import`, `export`, top-level `await`,
// `import.meta`) cannot run as a classic script. We parse it with acorn and
// rewrite it (in the spirit of Node's REPL top-level-await support):
//   import d, { a as b } from 'x'  ->  m = await import('x'); d = m.default; b = m.a;
//   export const x = 1             ->  x = 1
//   const/let/class/function       ->  hoisted to global `var`s
// and wrap the body in an async arrow function. Import bindings therefore
// become globals of this interpreter and are visible to later run() calls.
// ---------------------------------------------------------------------------

const parseOptions = {
  ecmaVersion: 'latest',
  sourceType: 'module',
  allowHashBang: true,
  allowAwaitOutsideFunction: true,
};

function noop() {}

function isTopLevel(state) {
  const a = state.ancestors;
  const parent = a[a.length - 2];
  if (parent === state.body) return true;
  return parent !== undefined &&
    /^Export(Named|Default)Declaration$/.test(parent.type) &&
    a[a.length - 3] === state.body;
}

const ownVisitors = {
  Function: noop,          // never look inside nested functions
  MetaProperty(node, state) {
    if (node.meta.name === 'import' && node.property.name === 'meta') {
      state.needsTransform = true;
      state.replace(node.start, node.end, '__nb_meta');
    }
  },
  AwaitExpression(node, state, c) {
    state.needsTransform = true;
    state.containsAwait = true;
    walk.base.AwaitExpression(node, state, c);
  },
  ForOfStatement(node, state, c) {
    if (node.await === true) {
      state.needsTransform = true;
      state.containsAwait = true;
    }
    walk.base.ForOfStatement(node, state, c);
  },
  ImportDeclaration(node, state) {
    state.needsTransform = true;
    const src = state.src;
    const tmp = `__nb_import_${state.tmp++}`;
    let opts = '';
    if (node.attributes && node.attributes.length) {
      opts = `, { with: { ${node.attributes.map((a) => src.slice(a.start, a.end)).join(', ')} } }`;
    }
    const spec = src.slice(node.source.start, node.source.end);
    let code = `const ${tmp} = await import(${spec}${opts});`;
    for (const s of node.specifiers) {
      const local = s.local.name;
      state.hoist(local);
      if (s.type === 'ImportNamespaceSpecifier') {
        code += ` ${local} = ${tmp};`;
      } else {
        const name = s.type === 'ImportDefaultSpecifier' ? 'default' :
          (s.imported.type === 'Identifier' ? s.imported.name : s.imported.value);
        code += ` ${local} = __nb_named(${tmp}, ${JSON.stringify(name)}, ${spec});`;
      }
    }
    state.replace(node.start, node.end, code);
  },
  ExportNamedDeclaration(node, state, c) {
    state.needsTransform = true;
    if (node.declaration) {
      state.replace(node.start, node.declaration.start, '');
      c(node.declaration, state);
    } else if (node.source) {
      const spec = state.src.slice(node.source.start, node.source.end);
      state.replace(node.start, node.end, `await import(${spec});`);
    } else {
      state.replace(node.start, node.end, '');   // export { a, b }: already global
    }
  },
  ExportAllDeclaration(node, state) {
    state.needsTransform = true;
    const spec = state.src.slice(node.source.start, node.source.end);
    state.replace(node.start, node.end, `await import(${spec});`);
  },
  ExportDefaultDeclaration(node, state, c) {
    state.needsTransform = true;
    const d = node.declaration;
    if ((d.type === 'FunctionDeclaration' || d.type === 'ClassDeclaration') && d.id) {
      state.replace(node.start, d.start, '');
      c(d, state);
    } else {
      // Expression form: becomes an expression statement (and the result
      // value when it is the last statement).
      state.defaultExports.add(node);
      c(d, state);
    }
  },
  FunctionDeclaration(node, state) {
    if (node.id && isTopLevel(state)) {
      state.prepend(node, `this.${node.id.name} = ${node.id.name}; `);
      state.hoist(node.id.name);
    }
    // do not descend into the body
  },
  ClassDeclaration(node, state, c) {
    if (node.id && isTopLevel(state)) {
      state.prepend(node, `${node.id.name} = `);
      state.append(node, ';');
      state.hoist(node.id.name);
    }
    walk.base.ClassDeclaration(node, state, c);
  },
  VariableDeclaration(node, state, c) {
    const kind = node.kind;
    const parent = state.ancestors[state.ancestors.length - 2];
    const isIterable = parent.type === 'ForOfStatement' || parent.type === 'ForInStatement';
    if (kind === 'var' || isTopLevel(state)) {
      state.edits.push(() => {
        state.replace(node.start, node.start + kind.length + (isIterable ? 1 : 0),
          isIterable ? '' : 'void' + (node.declarations.length === 1 ? '' : ' ('));
        if (!isIterable) {
          for (const decl of node.declarations) {
            state.prepend(decl, '(');
            state.append(decl, decl.init ? ')' : '=undefined)');
          }
          if (node.declarations.length !== 1) {
            state.append(node.declarations[node.declarations.length - 1], ')');
          }
        }
      });
      for (const decl of node.declarations) collectNames(decl.id, state.hoist);
    }
    walk.base.VariableDeclaration(node, state, c);
  },
};

function collectNames(p, add) {
  if (!p) return;
  switch (p.type) {
    case 'Identifier': add(p.name); break;
    case 'ObjectPattern': for (const prop of p.properties) collectNames(prop.type === 'RestElement' ? prop.argument : prop.value, add); break;
    case 'ArrayPattern': for (const el of p.elements) collectNames(el, add); break;
    case 'AssignmentPattern': collectNames(p.left, add); break;
    case 'RestElement': collectNames(p.argument, add); break;
  }
}

// acorn-walk visitors that keep track of ancestors.
const visitors = {};
for (const type of Object.keys(walk.base)) {
  const cb = ownVisitors[type] || walk.base[type];
  visitors[type] = (node, state, c) => {
    const isNew = node !== state.ancestors[state.ancestors.length - 1];
    if (isNew) state.ancestors.push(node);
    cb(node, state, c);
    if (isNew) state.ancestors.pop();
  };
}

// Returns null when the code can run unchanged as a classic script, otherwise
// the source of a script whose completion value is
//   async (__nb_named, __nb_meta) => ({ value }) | undefined
function transform(src) {
  let ast;
  try {
    ast = acorn.parse(src, parseOptions);
  } catch {
    return null;   // not valid module code (e.g. sloppy-mode only): run as-is
  }
  const out = src.split('');
  const hoisted = new Set();
  const state = {
    src, body: ast, ancestors: [], edits: [], tmp: 0,
    needsTransform: false, containsAwait: false,
    defaultExports: new Set(),
    hoist(name) { hoisted.add(name); },
    replace(from, to, str) {
      for (let i = from; i < to; i++) out[i] = '';
      if (from === to) str += out[from] ?? '';
      out[from] = str;
    },
    prepend(node, str) { out[node.start] = str + (out[node.start] ?? ''); },
    append(node, str) { out[node.end - 1] += str; },
  };
  walk.recursive(ast, state, visitors);
  if (!state.needsTransform) return null;
  for (const e of state.edits) e();

  // Hash-bang line is not valid inside a function body.
  if (src.startsWith('#!')) {
    const eol = src.indexOf('\n');
    state.replace(0, eol === -1 ? src.length : eol, '');
  }

  let last = null;
  for (let i = ast.body.length - 1; i >= 0; i--) {
    if (ast.body[i].type !== 'EmptyStatement') { last = ast.body[i]; break; }
  }
  if (last && last.type === 'ExpressionStatement') {
    state.prepend(last.expression, '{ value: (');
    state.prepend(last, 'return ');
    state.append(last.expression, ') }');
  }
  // `export default <expr>`: an expression statement, or the result value
  // when it is the last statement.
  for (const node of state.defaultExports) {
    const isLast = node === last;
    state.replace(node.start, node.declaration.start, isLast ? 'return { value: (' : '(');
    state.append(node.declaration, isLast ? ') };' : ');');
  }

  const decl = hoisted.size ? `var ${[...hoisted].join(', ')}; ` : '';
  return `${decl}(async (__nb_named, __nb_meta) => {${out.join('')}\n})`;
}

function named(ns, name, spec) {
  if (!(name in ns)) {
    throw new SyntaxError(`The requested module '${spec}' does not provide an export named '${name}'`);
  }
  return ns[name];
}

function makeMeta(file) {
  const url = pathToFileURL(file).href;
  return {
    url,
    filename: file,
    dirname: path.dirname(file),
    resolve: (specifier) => {
      if (/^(\.{0,2}\/|[a-zA-Z][a-zA-Z0-9+.-]*:)/.test(specifier)) return new URL(specifier, url).href;
      return pathToFileURL(createRequire(file).resolve(specifier)).href;
    },
  };
}

// Turn a value into a promise that never rejects: { ok, value } / { ok, error }.
// Rejections are thereby always "handled", so Node never treats them as
// unhandled rejections.
function settle(value) {
  return Promise.resolve(value).then(
    (v) => ({ ok: true, value: v }),
    (e) => ({ ok: false, error: e }));
}

return {
  base,
  transform,

  // Evaluate user code. Throws synchronously for synchronous errors.
  // Returns { async: false, value } or { async: true, promise } where promise
  // comes from settle().
  evaluate(code, filename) {
    const id = ++counter;
    const file = filename ? path.resolve(base, filename) :
      path.join(base, `__nodebridge_eval_${id}__.js`);
    const transformed = transform(code);
    if (transformed === null) {
      return { async: false, value: runScript(code, file) };
    }
    const fn = runScript(transformed, file);
    const p = fn(named, makeMeta(file)).then((r) => (r ? r.value : undefined));
    return { async: true, promise: settle(p) };
  },

  settle,
  isPromise: (v) => util.types.isPromise(v),
  importModule: (specifier) => settle(dynamicImport(specifier)),
  require: (specifier) => userRequire(specifier),
  inspect: (v) => util.inspect(v, { depth: 2, colors: false }),
  toString: (v) => String(v),
  typeOf: (v) => (v === null ? 'null' : typeof v),
  isPlainObject: (v) => {
    if (v === null || typeof v !== 'object') return false;
    const proto = Object.getPrototypeOf(v);
    return proto === Object.prototype || proto === null;
  },
  globalNames: () => Object.keys(globalThis),
  // Read a name from this interpreter's global namespace: global object
  // properties *and* top-level let/const/class bindings of earlier runs.
  lookup(name) {
    if (name in globalThis) return { found: true, value: globalThis[name] };
    if (!identRe.test(name)) return { found: false };
    try {
      return { found: true, value: runScript(name, referrer) };
    } catch (e) {
      if (e instanceof ReferenceError) return { found: false };
      throw e;
    }
  },
  assign(name, value) {
    if (!(name in globalThis) && identRe.test(name)) {
      let setter = null;
      try { setter = runScript(`(function (v) { ${name} = v; })`, referrer); } catch {}
      if (setter) { setter(value); return; }
    }
    globalThis[name] = value;
  },
  beginShutdown: () => {
    shuttingDown = true;
    for (const err of uncaught.splice(0)) reportFatal(err);
  },
  takeUncaught: () => (uncaught.length ? { error: uncaught.shift() } : undefined),
  describeError: (e) => {
    if (e instanceof Error || (e && typeof e === 'object' && 'stack' in e)) {
      return { name: String(e.name ?? 'Error'), message: String(e.message ?? ''), stack: String(e.stack ?? e) };
    }
    let s;
    try { s = util.inspect(e); } catch { s = String(e); }
    return { name: 'Error', message: s, stack: `Uncaught ${s}` };
  },
};
