// The Presentations page: every project is a presentation (the server makes one for each), its scenes in an order of
// your choosing, with videos between them, played full screen by presenter.js. Videos and rendered scenes stay in
// this browser (LocalFiles.js). "Save a copy" renders it all and keeps it on the server as a card of its own, fixed,
// that plays at once on any device: what the account's storage holds. For accounts (the server says so).

import { html, useEffect, useRef, useState } from "./lib.js";
import { chooseLocalFile, get, post, sendWithProgress } from "./api.js";
import { openAuth } from "./account.js";
import { deleteVideo, getVideo, putVideo } from "./LocalFiles.js";
import { prepare, present } from "./presenter.js";
import { emit, status, store } from "./store.js";
import { confirmDialog, Icon, openMenu, promptDialog } from "./ui.js";
import { Thumb } from "./home.js";

function ago(seconds) {
  if (!seconds) return "";
  const d = Date.now() / 1000 - seconds;
  if (d < 60) return "just now";
  for (const [size, unit] of [[31536000, "year"], [2592000, "month"], [86400, "day"], [3600, "hour"], [60, "minute"]]) {
    if (d >= size) {
      const n = Math.floor(d / size);
      return `${n} ${unit}${n > 1 ? "s" : ""} ago`;
    }
  }
  return "";
}

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
export const megabytes = (n) => (n >= 1024 ** 3 ? `${(n / 1024 ** 3).toFixed(1)} GB` : n >= 1024 * 1024
  ? `${(n / (1024 * 1024)).toFixed(n >= 10 * 1024 * 1024 ? 0 : 1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`);

const openPresentation = (id) => { store.presentationId = id; store.menu = null; emit(); };

// ---------------------------------------------------------------- saving a copy
/** Renders the presentation (scenes this browser kept already are used as they are), then sends every scene and
 *  video to the server as a new saved copy: a card of its own on this page. One at a time (store.saving). */
async function saveCopy(id, name) {
  if (store.saving) return;
  const abort = new AbortController();
  const step = (label, progress) => { store.saving = { label, progress, abort }; emit(); };
  step(`Getting ${name} ready`, 0);
  let copy = null;
  let urls = [];
  try {
    const data = await get(`/api/presentations/${id}/play`);
    const ready = await prepare(data, abort.signal, (label, f) => step(label, 0.6 * f), { needVideos: true });
    urls = ready.items.map((it) => it.src).filter((s) => s?.startsWith("blob:"));
    const away = ready.items.find((it) => it.elsewhere);
    if (away) throw new Error(`${away.name} is kept in another browser: save the copy there, or remove it.`);
    const send = ready.items.filter((it) => it.blob);
    if (!send.length) throw new Error("There's nothing in it to save.");
    copy = (await post("/api/saved", { from: id })).id;
    for (let i = 0; i < send.length; i += 1) {
      const it = send[i];
      const what = `Saving ${it.name} (${i + 1} of ${send.length})`;
      const query = new URLSearchParams({ kind: it.kind, name: it.name ?? "", ext: it.ext });
      await sendWithProgress(`/api/saved/${copy}/items?${query}`, it.blob,
        (f) => step(what, 0.6 + (0.4 * (i + f)) / send.length), abort.signal);
    }
    await post(`/api/saved/${copy}/done`);
    copy = null;
    status(`Saved a copy of ${name}. It's on the Presentations page.`, "ok");
    store.presentationsVersion = (store.presentationsVersion ?? 0) + 1;
  } catch (err) {
    if (err?.name !== "AbortError") status(err.message, "error");
    if (copy) post(`/api/saved/${copy}/delete`).catch(() => {}); // the part sent so far
  } finally {
    for (const u of urls) URL.revokeObjectURL(u);
    store.saving = null;
    emit();
  }
}

function SavingCard() {
  const s = store.saving;
  if (!s) return null;
  return html`<div class="pres-saving" role="status">
    <div class="pres-saving-label">${s.label}</div>
    <div class="pr-bar"><span style=${`width:${Math.round(100 * s.progress)}%`} /></div>
    <button class="btn small" onClick=${() => s.abort.abort()}><span class="lbl">Cancel</span></button>
  </div>`;
}

function Blank({ icon, title, children }) {
  return html`<div class="home-blank">
    <div class="ring"><${Icon} name=${icon} size=${20} /></div>
    <h3>${title}</h3>
    ${children}
  </div>`;
}

export function PresentationsPage() {
  const a = store.account;
  if (a?.accounts && !a.user) {
    return html`<main class="home-body">
      <div class="home-head"><h1>Presentations</h1></div>
      <${Blank} icon="present" title="Presentations are for accounts">
        <p>Sign in to present your projects: their scenes in any order, with your own videos between them.</p>
        <div class="acct-actions">
          <button class="btn" onClick=${() => openAuth("signin")}><span class="lbl">Sign in</span></button>
          <button class="btn primary" onClick=${() => openAuth("signup")}><span class="lbl">Sign up</span></button>
        </div>
      <//>
    </main>`;
  }
  return html`${store.presentationId ? html`<${Editor} id=${store.presentationId} />` : html`<${List} />`}
    <${SavingCard} />`;
}

// ---------------------------------------------------------------- the list
function List() {
  const [list, setList] = useState(null);
  const [failed, setFailed] = useState("");
  const refresh = () => get("/api/presentations").then((r) => { setList(r.presentations); setFailed(""); })
    .catch((err) => setFailed(err.message));
  useEffect(() => { refresh(); }, [store.presentationsVersion]);

  const rename = async (p) => {
    const name = await promptDialog({ title: "Rename presentation", message: "Name:", value: p.name, ok: "Rename" });
    if (!name || name === p.name) return;
    try {
      await post(p.saved ? `/api/saved/${p.id}` : `/api/presentations/${p.id}`, { name });
      refresh();
    } catch (err) { status(err.message, "error"); }
  };
  const remove = async (p) => {
    const ok = await confirmDialog({ title: `Delete the saved copy ${p.name}?`, danger: true, ok: "Delete",
      message: "Its rendered scenes and videos leave your storage. The project and its presentation stay." });
    if (!ok) return;
    try { await post(`/api/saved/${p.id}/delete`); refresh(); } catch (err) { status(err.message, "error"); }
  };
  const open = (p) => (p.saved ? present(p.id, true) : openPresentation(p.id));
  const reset = async (p) => {
    const ok = await confirmDialog({ title: `Reset ${p.name}?`, message: "It goes back to the project's scenes in "
      + "order and its name, and keeps up with the project again. Its videos leave it, and this browser.",
    ok: "Reset presentation", danger: true });
    if (!ok) return;
    try {
      const before = await get(`/api/presentations/${p.id}`);
      await post(`/api/presentations/${p.id}/reset`);
      for (const it of before.items) if (it.kind === "video") deleteVideo(it.local); // they leave this browser too
      refresh();
    } catch (err) { status(err.message, "error"); }
  };
  const menu = (e, p) => {
    e.stopPropagation();
    e.preventDefault();
    const r = e.currentTarget.getBoundingClientRect?.() ?? { right: e.clientX + 180, bottom: e.clientY };
    openMenu(p.saved ? [
      { label: "Present", onClick: () => present(p.id, true) },
      { label: "Rename…", onClick: () => rename(p) },
      { separator: true },
      { label: "Delete…", onClick: () => remove(p) },
    ] : [
      { label: "Present", onClick: () => present(p.id) },
      { label: "Edit", onClick: () => openPresentation(p.id) },
      { label: "Rename…", onClick: () => rename(p) },
      { label: "Save a copy", disabled: !!store.saving || !p.items, onClick: () => saveCopy(p.id, p.name) },
      { separator: true },
      { label: "Reset…", onClick: () => reset(p) },
    ], e.type === "contextmenu" ? e.clientX : r.right - 180, e.type === "contextmenu" ? e.clientY : r.bottom + 4);
  };

  let body;
  if (failed) {
    body = html`<${Blank} icon="x" title="Couldn't load your presentations"><p>${failed}</p>
      <button class="btn" onClick=${refresh}><span class="lbl">Try again</span></button><//>`;
  } else if (!list) {
    body = null;
  } else if (!list.length) {
    body = html`<${Blank} icon="present" title="No presentations yet">
      <p>Every project is a presentation: make one and it shows up here, its scenes in order.</p>
    <//>`;
  } else {
    body = html`<div class="home-grid">${list.map((p) => html`<div key=${p.id} class="pcard" tabindex="0"
        onClick=${() => open(p)} onContextMenu=${(e) => menu(e, p)}
        onKeyDown=${(e) => e.key === "Enter" && e.target === e.currentTarget && open(p)}>
      <${Thumb} key=${`${p.project}-${p.project_modified}`}
        p=${{ id: p.project, modified: p.project_modified, current: p.project_current, broken: !p.project_name }} />
      <div class="pbody">
        <div class="pline"><span class="pname" title=${p.name}>${p.name}</span>
          <span class="pres-card-actions">
            <button class="btn small icon ghost" title="Present" aria-label="Present"
              onClick=${(e) => { e.stopPropagation(); present(p.id, !!p.saved); }}><${Icon} name="play" /></button>
            <button class="btn small icon ghost more" title="More" aria-label="More" onClick=${(e) => menu(e, p)}>
              <${Icon} name="more" /></button>
          </span></div>
        <div class="psub">${p.saved ? html`<span class="pres-saved-tag">Saved copy</span>${ago(p.created)}`
          : `${p.name !== p.project_name ? `From ${p.project_name} · ` : ""}Edited ${ago(Math.max(p.modified, p.project_modified))}`}</div>
        <div class="meta">${[plural(p.items - p.videos, "scene"), p.videos && plural(p.videos, "video"),
          p.saved && megabytes(p.size)].filter(Boolean).join(" · ")}</div>
      </div>
    </div>`)}</div>`;
  }
  return html`<main class="home-body">
    <div class="home-head"><h1>Presentations</h1></div>
    ${body}
  </main>`;
}

// ---------------------------------------------------------------- one presentation
function Editor({ id }) {
  const [p, setP] = useState(null);
  const [failed, setFailed] = useState("");
  const [adding, setAdding] = useState(""); // a video's name while it is kept in this browser
  const [here, setHere] = useState(null); // the ids of the presentation's videos kept in this browser
  const [dragging, setDragging] = useState(null);
  const [over, setOver] = useState(null);
  const addBtn = useRef();
  const latest = useRef(null); // the presentation as shown now (an upload ends after edits made while it ran)
  latest.current = p;
  useEffect(() => {
    get(`/api/presentations/${id}`).then(setP).catch((err) => setFailed(err.message));
  }, [id]);
  const videoIds = (p?.items ?? []).filter((it) => it.kind === "video").map((it) => it.local).join(" ");
  useEffect(() => {
    if (!videoIds) { setHere(new Set()); return; }
    Promise.all(videoIds.split(" ").map(async (v) => ((await getVideo(v)) ? v : null)))
      .then((list) => setHere(new Set(list.filter(Boolean))));
  }, [videoIds]);
  const back = () => { store.presentationId = null; emit(); };
  if (failed) {
    return html`<main class="home-body"><${Blank} icon="x" title="Couldn't open the presentation"><p>${failed}</p>
      <button class="btn" onClick=${back}><span class="lbl">Back to presentations</span></button><//></main>`;
  }
  if (!p) return html`<main class="home-body" />`;

  const strip = (list) => list.map(({ id: iid, kind, scene, local, name, size }) => (kind === "scene"
    ? { id: iid, kind, scene } : { id: iid, kind, local, name, size }));
  /** Shows the change at once (items keep their names meanwhile), then the presentation as the server keeps it.
   *  Resolves with whether it was saved. */
  const save = async (patch) => {
    const before = latest.current;
    if (patch.items) setP({ ...before, items: patch.items });
    try {
      setP(await post(`/api/presentations/${id}`, patch.items ? { ...patch, items: strip(patch.items) } : patch));
      return true;
    } catch (err) {
      setP(before);
      status(err.message, "error");
      return false;
    }
  };
  const items = p.items;
  const move = (from, to) => {
    if (to < 0 || to >= items.length || from === to) return;
    const list = [...items];
    list.splice(to, 0, list.splice(from, 1)[0]);
    save({ items: list });
  };
  const removeAt = async (i) => {
    const it = items[i];
    const rest = items.filter((_, k) => k !== i);
    // the video leaves this browser too, once nothing here holds it
    if (await save({ items: rest }) && it.kind === "video" && !rest.some((r) => r.local === it.local)) deleteVideo(it.local);
  };
  const addScene = (scene) => save({ items: [...items, { kind: "scene", scene: scene.id, name: scene.name }] });
  const addMenu = () => {
    const r = addBtn.current.getBoundingClientRect();
    const scenes = p.scenes.map((s) => ({ label: s.name, onClick: () => addScene(s) }));
    openMenu(scenes.length ? [{ section: "Scenes of the project" }, ...scenes]
      : [{ label: "The project has no scenes", disabled: true }], r.left, r.bottom + 6,
    { kind: "dd", anchor: addBtn.current, above: r.top - 6 });
  };
  const addVideo = async () => {
    const file = await chooseLocalFile("video/mp4,video/webm,video/quicktime,.mp4,.webm,.mov,.m4v");
    if (!file) return;
    setAdding(file.name);
    try {
      const local = await putVideo(file); // kept in this browser, never sent (until a copy is saved)
      setHere((h) => new Set([...(h ?? []), local]));
      // after the items as they are now: they may have been moved or removed meanwhile
      const added = { kind: "video", local, name: file.name, size: file.size };
      if (await save({ items: [...latest.current.items, added] })) status(`Added ${file.name}.`, "ok");
      else deleteVideo(local);
    } catch (err) {
      status(err?.message || "This browser couldn't keep that video.", "error");
    } finally {
      setAdding("");
    }
  };
  const rename = async (name) => { if (name.trim() && name.trim() !== p.name) save({ name: name.trim() }); };
  const drop = (to) => {
    if (dragging !== null) move(dragging, to > dragging ? to - 1 : to);
    setDragging(null);
    setOver(null);
  };

  return html`<main class="home-body pres-edit">
    <div class="pres-top">
      <button class="btn ghost small icon" title="Back to presentations" aria-label="Back" onClick=${back}>
        <${Icon} name="left" /></button>
      <input class="pres-name" value=${p.name} aria-label="Presentation name" maxlength="80"
        onBlur=${(e) => rename(e.target.value)} onKeyDown=${(e) => e.key === "Enter" && e.target.blur()} />
      <div class="spacer" />
      <button class="btn" disabled=${!items.length || !!store.saving} title="Render it all and keep it in your storage, as a card of its own that plays at once on any device"
        onClick=${() => saveCopy(id, p.name)}><${Icon} name="save" tight /><span class="lbl">Save a copy</span></button>
      <button class="btn primary" disabled=${!items.length} onClick=${() => present(id)}>
        <${Icon} name="play" tight /><span class="lbl">Present</span></button>
    </div>
    <ol class="pres-items" onDragOver=${(e) => e.preventDefault()}>
      ${items.map((it, i) => html`<li key=${it.id}
          class=${`pres-item ${it.missing ? "missing" : ""} ${dragging === i ? "dragging" : ""} ${over === i ? "over" : ""}`}
          draggable="true" onDragStart=${(e) => { setDragging(i); e.dataTransfer.effectAllowed = "move"; }}
          onDragEnd=${() => { setDragging(null); setOver(null); }}
          onDragOver=${(e) => { e.preventDefault(); setOver(i); }} onDrop=${(e) => { e.preventDefault(); drop(i); }}>
        <span class="pi-grip" aria-hidden="true"><${Icon} name="grip" size=${15} /></span>
        <span class="pi-num">${i + 1}</span>
        <span class="pi-kind"><${Icon} name=${it.kind === "video" ? "film" : "layers"} /></span>
        <span class="pi-what">
          <span class="pi-name">${it.name ?? "Deleted scene"}</span>
          <span class="pi-sub">${it.missing ? "This scene was deleted" : it.kind !== "video" ? "Scene"
            : here && !here.has(it.local) ? `Video · ${megabytes(it.size)} · kept in another browser`
              : `Video · ${megabytes(it.size)}`}</span>
        </span>
        <span class="pi-acts">
          <button class="btn small icon ghost" title="Move up" aria-label="Move up" disabled=${i === 0}
            onClick=${() => move(i, i - 1)}><${Icon} name="up" /></button>
          <button class="btn small icon ghost" title="Move down" aria-label="Move down" disabled=${i === items.length - 1}
            onClick=${() => move(i, i + 1)}><${Icon} name="down" /></button>
          <button class="btn small icon ghost" title="Remove" aria-label="Remove" onClick=${() => removeAt(i)}>
            <${Icon} name="x" /></button>
        </span>
      </li>`)}
      ${dragging !== null && html`<li class=${`pres-end ${over === items.length ? "over" : ""}`}
        onDragOver=${(e) => { e.preventDefault(); setOver(items.length); }} onDrop=${(e) => { e.preventDefault(); drop(items.length); }} />`}
    </ol>
    ${!items.length && html`<p class="pres-empty">Nothing to show yet: add a scene or a video.</p>`}
    <div class="pres-add">
      <button ref=${addBtn} class="btn" disabled=${!p.project_name} onClick=${addMenu}>
        <${Icon} name="plus" tight /><span class="lbl">Add scene</span></button>
      <button class="btn" disabled=${!!adding} onClick=${addVideo}>
        <${Icon} name="film" tight /><span class="lbl">Add video</span></button>
      ${adding && html`<span class="pres-upload">Adding ${adding}…</span>`}
    </div>
  </main>`;
}
