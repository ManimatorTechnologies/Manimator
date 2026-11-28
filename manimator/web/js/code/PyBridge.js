// Libraries (Python packages, server/kits.py) in the browser: Pyodide runs their Python, and the `manim`
// module they import (code/manim.py) hands every object and animation they make to the browser engine. Each library
// version is written into this Python (LIBRARIES) and imported by its own name; the editor's sandbox
// (web/sandbox/main.js) and the chat's player make engine classes of its classes with libraryClasses
// (code/Libraries.js).
//
//   const py = await loadPython();
//   const classes = await py.libraryClasses(lib, names);   // {name: engine class}

import * as API from "../engine/KitApi.js";
import { ANIMATIONS, AnimationBuilder } from "../engine/anim/index.js";
import { Animation } from "../engine/anim/animation.js";
import { config } from "../engine/manim/config.js";
import { Mobject } from "../engine/manim/mobject.js";
import { callMethod, splitArgs } from "../engine/manim/pymethods.js";
import { pyCall } from "../engine/manim/pycall.js";
import { CLASSES } from "../engine/plan/names.js";
import { RATE_FUNCTIONS } from "../engine/core/rates.js";
import { SCENE_KINDS } from "../engine/scene/kinds.js";

export const PYODIDE = "https://cdn.jsdelivr.net/pyodide/v0.26.4/full/";
const LIBRARIES = "/lib/libraries"; // the Python libraries, each in its package folder

const isNumbers = (v, depth = 0) => (Array.isArray(v) || ArrayBuffer.isView(v))
  && v.length > 0 && depth < 3 && Array.from(v).every((x) => typeof x === "number" || isNumbers(x, depth + 1));
const plain = (v) => Array.from(v, (x) => (typeof x === "number" ? x : plain(x)));

const engineClass = (name) => (Object.hasOwn(CLASSES, name) ? CLASSES[name]
  : Object.hasOwn(ANIMATIONS, name) ? ANIMATIONS[name] : null);

/** The engine as code/manim.py sees it (the "_manimator" module). */
function makeBridge() {
  const ids = new WeakMap();
  let nextId = 1;
  const subclasses = []; // the classes made for Python subclasses (`subclass`), by their pyIndex
  const parentName = (C) => {
    for (let P = Object.getPrototypeOf(C); P && P !== Function.prototype; P = Object.getPrototypeOf(P)) {
      if (CLASSES[P.name] === P || ANIMATIONS[P.name] === P) return P.name;
    }
    return null;
  };
  return {
    classes: () => Object.keys(CLASSES).map((n) => [n, parentName(CLASSES[n])]),
    animations: () => Object.keys(ANIMATIONS).map((n) => [n, parentName(ANIMATIONS[n])]),
    /** The methods a class defines (its own and those of unlisted classes between it and its listed parent), as
     *  Python class attributes: `VGroup.add(self, ...)` and `super().add(...)` then work. */
    methods: (name) => {
      const C = Object.hasOwn(CLASSES, name) ? CLASSES[name] : Object.hasOwn(ANIMATIONS, name) ? ANIMATIONS[name] : null;
      if (typeof C !== "function") return [];
      const parent = parentName(C);
      const stop = parent ? (CLASSES[parent] ?? ANIMATIONS[parent]).prototype : Object.prototype;
      const names = new Set();
      for (let proto = C.prototype; proto && proto !== stop && proto !== Object.prototype;
        proto = Object.getPrototypeOf(proto)) {
        for (const n of Object.getOwnPropertyNames(proto)) {
          if (n.startsWith("_") || n === "constructor") continue;
          if (typeof Object.getOwnPropertyDescriptor(proto, n).value === "function") names.add(n);
        }
      }
      return [...names];
    },
    sceneKinds: () => Object.keys(SCENE_KINDS),
    constants: () => Object.entries(API).filter(([n, v]) => !(n in CLASSES) && !(n in ANIMATIONS)
      && (typeof v !== "function" || RATE_FUNCTIONS[n] === v)).map(([n]) => n),
    constant: (name) => API[name],
    config: () => config,
    make: (name, args, kwargs) => pyCall(CLASSES[name] ?? ANIMATIONS[name], args, kwargs),
    makeWith: (Cls, args, kwargs) => pyCall(Cls, args, kwargs),
    call: (obj, name, args, kwargs) => callMethod(obj, name, args, kwargs),
    /** Python's `EngineClass.name(self, ...)` and super().name(...): that class's method, even when `obj`'s class
     *  overrides it. */
    callAs: (obj, className, name, args, kwargs) => {
      const fn = engineClass(className)?.prototype?.[name];
      if (typeof fn !== "function") throw new TypeError(`${className} has no method ${name}`);
      return callMethod(obj, name, args, kwargs, fn);
    },
    hasMethod: (className, name) => typeof engineClass(className)?.prototype?.[name] === "function",
    engineClass,
    /** The class of a Python subclass of the engine's class `base`: each method in `overrides` calls Python's
     *  (`dispatch(this, name, args, kwargs)`), also when the engine itself calls it (Manim's virtual methods). */
    subclass: (base, name, overrides, dispatch) => {
      const Base = engineClass(base);
      const Sub = { [name]: class extends Base {} }[name];
      for (const m of overrides) {
        Sub.prototype[m] = function override(...args) {
          const [a, kw] = splitArgs(m, args);
          return dispatch(this, m, a, kw);
        };
      }
      Sub.pyIndex = subclasses.length;
      subclasses.push(Sub);
      return Sub;
    },
    /** The Python subclass an engine object was made as (its index), or -1. */
    pyIndex: (obj) => (Object.hasOwn(obj.constructor ?? {}, "pyIndex") ? obj.constructor.pyIndex : -1),
    /** A class the engine can make (`Cls.make(kw)`, as Graph makes its vertex_type) that Python makes: `make(kw)`. */
    factory: (Cls, make) => ({ [Cls.name]: class extends Cls {
      static make(kw = {}) {
        return make(kw);
      }
    } })[Cls.name],
    entries: (obj) => (obj instanceof Map ? [...obj.entries()] : Object.entries(obj ?? {})),
    attrKind: (obj, name) => (!(name in obj) ? "missing" : typeof obj[name] === "function" ? "method" : "value"),
    get: (obj, name) => obj[name],
    set: (obj, name, value) => { obj[name] = value; },
    has: (obj, name) => name in obj,
    id: (obj) => {
      if (!ids.has(obj)) ids.set(obj, nextId++);
      return ids.get(obj);
    },
    kind: (v) => {
      if (v instanceof Mobject) return "mobject";
      if (v instanceof Animation) return "animation";
      if (v instanceof AnimationBuilder) return "builder";
      if (v instanceof Map) return "map";
      if (v !== null && typeof v === "object" && Object.getPrototypeOf(v) === Object.prototype) return "dict";
      if (isNumbers(v)) return "numbers";
      if (Array.isArray(v)) return "array";
      return "other";
    },
    numbers: (v) => plain(v),
    className: (obj) => {
      for (let C = obj.constructor; C && C !== Object; C = Object.getPrototypeOf(C)) {
        if (CLASSES[C.name] === C || ANIMATIONS[C.name] === C) return C.name;
      }
      return null;
    },
    animate: (mob) => new AnimationBuilder(mob),
    builderArgs: (b, kwargs) => b.withArgs(kwargs),
    builderCall: (b, name, args, kwargs) => b.call(name, args, kwargs),
    /** A Python callable as the engine calls it; `takesDt`: an updater with a dt parameter. */
    fn: (py, takesDt) => {
      const f = (...args) => py(...args);
      if (takesDt !== null) f.takesDt = takesDt;
      return f;
    },
    array: () => [],
    object: () => ({}),
  };
}

const NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;

let loading = null;

/** Loads Pyodide (once), numpy and the `manim` module. */
export function loadPython({ manimUrl = new URL("./manim.py", import.meta.url).href } = {}) {
  loading ??= (async () => {
    const { loadPyodide } = await import(`${PYODIDE}pyodide.mjs`);
    const pyodide = await loadPyodide({ indexURL: PYODIDE });
    await pyodide.loadPackage("numpy");
    const source = await (await fetch(manimUrl)).text();
    pyodide.FS.mkdirTree("/lib/manimator/manim");
    pyodide.FS.writeFile("/lib/manimator/manim/__init__.py", source);
    pyodide.FS.mkdirTree(LIBRARIES);
    pyodide.runPython(`import sys; sys.path.insert(0, '/lib/manimator'); sys.path.insert(1, '${LIBRARIES}')`);
    pyodide.registerJsModule("_manimator", makeBridge());
    return pyodide;
  })();
  return loading.then((pyodide) => new PythonRunner(pyodide));
}

class PythonRunner {
  constructor(pyodide) {
    this.pyodide = pyodide;
    this.libraries = new Map(); // package -> the library version written for it ("id:version")
  }

  /** Writes one library version ({package, id, version, requires, files: {path: text}}) into LIBRARIES (once; a
   *  package of another version written before is replaced and imported afresh) and loads the Pyodide packages it
   *  needs. */
  async addLibrary(lib) {
    const pkg = String(lib?.package);
    if (!NAME.test(pkg)) throw new Error(`${pkg} isn't a package name`);
    const key = `${lib.id}:${lib.version}`;
    if (this.libraries.get(pkg) !== key) {
      if (this.libraries.has(pkg)) this.removeLibrary(pkg);
      const { FS } = this.pyodide;
      for (const [path, text] of Object.entries(lib.files ?? {})) {
        const parts = String(path).split("/");
        if (parts[0] !== pkg || parts.some((p) => !p || p === "." || p === "..")) continue;
        FS.mkdirTree(`${LIBRARIES}/${parts.slice(0, -1).join("/")}`);
        FS.writeFile(`${LIBRARIES}/${path}`, String(text));
      }
      this.forget(pkg);
      this.libraries.set(pkg, key);
    }
    const needs = (Array.isArray(lib.requires) ? lib.requires : []).map(String);
    if (needs.length) await this.pyodide.loadPackage(needs);
  }

  removeLibrary(pkg) {
    const { FS } = this.pyodide;
    const remove = (dir) => {
      if (!FS.analyzePath(dir).exists) return;
      for (const name of FS.readdir(dir)) {
        if (name === "." || name === "..") continue;
        const path = `${dir}/${name}`;
        if (FS.isDir(FS.stat(path).mode)) remove(path);
        else FS.unlink(path);
      }
      FS.rmdir(dir);
    };
    remove(`${LIBRARIES}/${pkg}`);
    this.forget(pkg);
    this.libraries.delete(pkg);
  }

  forget(pkg) {
    this.pyodide.runPython(
      `import sys\nfor _m in [m for m in sys.modules if m == '${pkg}' or m.startswith('${pkg}.')]: del sys.modules[_m]`);
  }

  /** The editor's classes of a library version (`names`), as engine classes that build them in Python: {name: class}
   *  (manim.py _library_classes). */
  async libraryClasses(lib, names) {
    await this.addLibrary(lib);
    const make = this.pyodide.runPython("import manim; manim._library_classes");
    try {
      const out = make(String(lib.package), names.map(String).filter((n) => NAME.test(n)));
      return out;
    } finally {
      make.destroy();
    }
  }
}
