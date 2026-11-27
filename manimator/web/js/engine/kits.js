// Customizations (server/kits.py) are Python libraries: their classes join the names scene plans call ({"call":
// "BohrAtom"}), the way `from manimchem import BohrAtom` adds them to the generated code. The engine builds them by
// calling the Python class (web/js/code/Libraries.js), which on the site runs only inside the sandboxed frames
// (web/sandbox/); the chat player (web/mcp/player.html) loads them itself, and the server's previews use stand-ins
// (web/mcp/render.html).

import { Animation } from "./anim/animation.js";
import { ANIMATIONS } from "./anim/index.js";
import { Mobject } from "./manim/mobject.js";
import { CLASSES } from "./plan/names.js";

const registered = new Map(); // class name -> the type registered under it ("kit:<library>:<version>:<Class>")
const modules = new Map(); // "library:version" -> its classes (a promise): a version's classes load together

/** Puts a customization's class under its name. Returns whether this replaced a different one (built objects
 *  cached under that name are stale then). */
export function registerKitClass(kit, Cls, key = kit.type) {
  const isObject = kit.kind === "object";
  const base = isObject ? Mobject : Animation;
  if (typeof Cls !== "function" || !(Cls === base || Cls.prototype instanceof base)) {
    throw new Error(`${kit.class}: it must be a class that extends ${isObject
      ? "a Manim object (VGroup, VMobject...)" : "Animation"}`);
  }
  if (!isObject && kit.class in CLASSES) throw new Error(`${kit.class} is already an object's name`);
  const replaced = registered.has(kit.class) && registered.get(kit.class) !== key;
  (isObject ? CLASSES : ANIMATIONS)[kit.class] = Cls;
  registered.set(kit.class, key);
  return replaced;
}

/** Registers each customization of a plan's `kits` ([{type, class, kind, library, version, package}]) whose class
 *  isn't registered yet. `libraries`: "library:version" -> the version's package ({package, requires, files}, from
 *  /api/libraries/...); `load(pkg, classes)` makes those classes of it ({class name: engine class}). A version's
 *  classes load once, together. Returns whether a class was replaced. */
export async function registerKits(kits = [], libraries = {}, load) {
  let replaced = false;
  const versions = new Map();
  for (const kit of kits) {
    if (registered.get(kit.class) === kit.type) continue;
    const key = `${kit.library}:${kit.version}`;
    if (!versions.has(key)) versions.set(key, []);
    versions.get(key).push(kit);
  }
  for (const [key, list] of versions) {
    const pkg = libraries[key];
    if (!pkg) throw new Error(`${list[0].class}: its library didn't arrive`);
    if (!modules.has(key)) {
      const loading = load(pkg, list.map((k) => k.class));
      loading.catch(() => modules.delete(key));
      modules.set(key, loading);
    }
    let classes;
    try {
      classes = await modules.get(key);
    } catch (e) {
      throw new Error(`${pkg.package ?? list[0].package}: it failed to load (${e?.message ?? e})`);
    }
    for (const kit of list) {
      if (typeof classes[kit.class] !== "function") {
        // a class this version didn't load yet (another object of it, first used now): load it too
        modules.delete(key);
        const more = await load(pkg, [kit.class]);
        classes = { ...classes, ...more };
        modules.set(key, Promise.resolve(classes));
      }
      replaced = registerKitClass(kit, classes[kit.class]) || replaced;
    }
  }
  return replaced;
}
