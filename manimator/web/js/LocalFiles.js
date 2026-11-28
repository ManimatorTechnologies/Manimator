// What presentations keep in this browser (IndexedDB), never on the server: scenes rendered for presenting, so a
// scene renders again only once it changes, and the videos added to presentations. Each account signed in on this
// browser has its own. A saved copy (presentations.js) is what puts a presentation on the server.

import { store } from "./store.js";

const DB = "Manimator";
const RENDERS = "renders"; // key "<who>/<project>/<scene>/<hash>": { blob, ext, size, at }
const VIDEOS = "videos"; // key "<who>/<id>": { blob, name, type, size, at }

let opening = null;

function open() {
  opening ??= new Promise((resolve, reject) => {
    const req = indexedDB.open(DB, 1);
    req.onupgradeneeded = () => {
      for (const name of [RENDERS, VIDEOS]) if (!req.result.objectStoreNames.contains(name)) req.result.createObjectStore(name);
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error ?? new Error("This browser can't keep files."));
  });
  opening.catch(() => { opening = null; });
  return opening;
}

const who = () => store.account?.user?.email ?? "local";
const done = (req) => new Promise((resolve, reject) => {
  req.onsuccess = () => resolve(req.result);
  req.onerror = () => reject(req.error);
});

async function run(name, mode, fn) {
  const db = await open();
  const tx = db.transaction(name, mode);
  const finished = new Promise((resolve, reject) => {
    tx.oncomplete = resolve;
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error ?? new Error("Not kept: the browser has no room."));
  });
  const result = await fn(tx.objectStore(name));
  await finished;
  return result;
}

/** Every [key, value] of one store whose key starts with `prefix`. */
const entries = (name, prefix) => run(name, "readonly", async (s) => {
  const range = IDBKeyRange.bound(prefix, `${prefix}￿`);
  const [keys, values] = await Promise.all([done(s.getAllKeys(range)), done(s.getAll(range))]);
  return keys.map((k, i) => [k, values[i]]);
});

// ---------------------------------------------------------------- rendered scenes
/** A scene's video as rendered at `hash` (its plan and quality), or null. */
export async function getRender(project, scene, hash) {
  try {
    return (await run(RENDERS, "readonly", (s) => done(s.get(`${who()}/${project}/${scene}/${hash}`)))) ?? null;
  } catch {
    return null;
  }
}

/** Keep a scene's video; the scene's older renders go. */
export async function putRender(project, scene, hash, blob, ext) {
  const prefix = `${who()}/${project}/${scene}/`;
  const old = await entries(RENDERS, prefix);
  await run(RENDERS, "readwrite", (s) => {
    for (const [k] of old) if (k !== `${prefix}${hash}`) s.delete(k);
    s.put({ blob, ext, size: blob.size, at: Date.now() }, `${prefix}${hash}`);
  });
}

export const clearRenders = async () => {
  const old = await entries(RENDERS, `${who()}/`);
  await run(RENDERS, "readwrite", (s) => { for (const [k] of old) s.delete(k); });
};

// ---------------------------------------------------------------- videos
const newId = () => [...crypto.getRandomValues(new Uint8Array(8))].map((b) => b.toString(16).padStart(2, "0")).join("");

/** Keep a video chosen from this computer: resolves with its id (what the presentation's item holds). */
export async function putVideo(file) {
  const id = newId();
  await run(VIDEOS, "readwrite", (s) => s.put({ blob: file, name: file.name, type: file.type, size: file.size,
    at: Date.now() }, `${who()}/${id}`));
  return id;
}

/** { blob, name, size } of a video kept here, or null (kept in another browser, or cleared). */
export async function getVideo(id) {
  try {
    return (await run(VIDEOS, "readonly", (s) => done(s.get(`${who()}/${id}`)))) ?? null;
  } catch {
    return null;
  }
}

export const deleteVideo = (id) => run(VIDEOS, "readwrite", (s) => s.delete(`${who()}/${id}`)).catch(() => {});

/** What this browser keeps for this account: { renders, videos } in bytes. */
export async function usage() {
  try {
    const sum = (list) => list.reduce((n, [, v]) => n + (v?.size ?? 0), 0);
    const [renders, videos] = await Promise.all([entries(RENDERS, `${who()}/`), entries(VIDEOS, `${who()}/`)]);
    return { renders: sum(renders), videos: sum(videos) };
  } catch {
    return { renders: 0, videos: 0 };
  }
}
