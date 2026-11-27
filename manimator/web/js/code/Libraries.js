// Customizations' classes for the visual editor's engine (engine/kits.js registerKits): Python loads (Pyodide,
// code/PyBridge.js) the first time a scene uses one, the library version is written into it, and each class becomes
// an engine class whose make() calls the Python class with the object's settings.
//
//   await registerKits(plan.kits, libraries, loadLibrary);

import { loadPython } from "./PyBridge.js";

/** {class name: engine class} for `classes` of a library version ({package, id, version, requires, files}). */
export async function loadLibrary(lib, classes) {
  const py = await loadPython();
  return py.libraryClasses(lib, classes);
}
