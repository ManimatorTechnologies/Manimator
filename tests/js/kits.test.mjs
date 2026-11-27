// Customizations (server/kits.py) are Python libraries: engine/kits.js registers the classes a scene plan uses,
// made by a loader (in the browser, code/Libraries.js builds them with Pyodide; here a stand-in), once per library
// version. The "manimator" module (KitApi.js), which the browser's Python reads Manim's names from, is current.
import { test } from "node:test";
import assert from "node:assert/strict";

const { kitApiSource } = await import("../../tools/MakeKitApi.mjs");
const apiNow = kitApiSource();
const { registerKitClass, registerKits } = await import("../../manimator/web/js/engine/kits.js");
const { CLASSES } = await import("../../manimator/web/js/engine/plan/names.js");
const { ANIMATIONS } = await import("../../manimator/web/js/engine/anim/index.js");
const { readFileSync } = await import("node:fs");

const entry = (cls, kind, version = 1) => ({ type: `kit:abcdefabcdef:${version}:${cls}`, class: cls, kind,
  library: "abcdefabcdef", version, package: "rings" });

/** A loader that makes stand-in classes, and counts what it was asked. */
function loader() {
  const asked = [];
  const load = async (pkg, classes) => {
    asked.push([pkg.package, ...classes]);
    return Object.fromEntries(classes.map((c) => [c, c.startsWith("Ring") || c === "Badge"
      ? class extends CLASSES.VGroup {} : class extends ANIMATIONS.Animation {}]));
  };
  return { asked, load };
}

test("the manimator module is current with the engine", () => {
  const file = new URL("../../manimator/web/js/engine/KitApi.js", import.meta.url);
  assert.equal(readFileSync(file, "utf8").replaceAll("\r\n", "\n"), apiNow);
});

test("a library version's classes load together, once", async () => {
  const { asked, load } = loader();
  const libraries = { "abcdefabcdef:1": { package: "rings", files: {} } };
  await registerKits([entry("Ring", "object"), entry("Pulse", "animation")], libraries, load);
  assert.deepEqual(asked, [["rings", "Ring", "Pulse"]]);
  assert.ok(CLASSES.Ring && ANIMATIONS.Pulse);
  await registerKits([entry("Ring", "object")], libraries, load); // registered already
  assert.equal(asked.length, 1);
  await registerKits([entry("Badge", "object")], libraries, load); // another class of the same version, later
  assert.deepEqual(asked.at(-1), ["rings", "Badge"]);
  assert.ok(CLASSES.Badge);
});

test("a class name that now means another version is reported as replaced", async () => {
  const { load } = loader();
  const libraries = { "abcdefabcdef:2": { package: "rings", files: {} } };
  assert.equal(await registerKits([entry("Ring", "object", 2)], libraries, load), true);
  assert.equal(await registerKits([entry("Ring", "object", 2)], libraries, load), false);
});

test("a library that didn't arrive or fails to load is an error", async () => {
  await assert.rejects(registerKits([entry("Lost", "object", 9)], {}, async () => ({})), /didn't arrive/);
  const libraries = { "abcdefabcdef:8": { package: "rings", files: {} } };
  await assert.rejects(registerKits([entry("Broken", "object", 8)], libraries, async () => {
    throw new Error("no Python");
  }), /rings: it failed to load \(no Python\)/);
});

test("only a class of the right kind can be registered", () => {
  assert.throws(() => registerKitClass(entry("Odd", "object"), class {}), /extends a Manim object/);
  assert.throws(() => registerKitClass(entry("Odd", "animation"), CLASSES.Circle), /extends Animation/);
  assert.throws(() => registerKitClass(entry("Circle", "animation"), ANIMATIONS.Animation), /already an object's name/);
});
