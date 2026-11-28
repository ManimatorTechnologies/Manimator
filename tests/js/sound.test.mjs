// Sounds in the engine (engine/sound.js): a plan's "sounds" (manimator/plan.py) are played and mixed, never built
// like pictures, and the add_sound calls the plan makes where Manim would draw nothing.
import { test } from "node:test";
import assert from "node:assert/strict";
import { loadDejaVu } from "./helpers.mjs";

await loadDejaVu();
const { isAudio, planSounds } = await import("../../manimator/web/js/engine/sound.js");
const { buildObjects, loadPlanAssets, planAssets } = await import("../../manimator/web/js/engine/plan/build.js");
const { Timeline } = await import("../../manimator/web/js/engine/scene/timeline.js");

const circle = { id: "c1", var: "circle", type: "Circle", call: { call: "Circle", kwargs: { radius: 1 } }, post: [],
  deps: [], error: null };
const sound = { id: "s1", var: "sound", type: "kit:abc:1:Sound",
  call: { call: "Sound", kwargs: { file: { asset: "Voice-0123abcd.mp3" }, gain: -6 } }, post: [], deps: [], error: null };
const addSound = (name) => ({ do: { call: "add_sound", on: { attr: "self" }, args: [{ asset: name }] } });

const plan = {
  version: 1,
  scene: { id: "x", name: "Talk", kind: "Scene", three_d: false, moving_camera: false, init: {} },
  background: "#000000",
  setup: [],
  objects: [circle],
  add: [{ do: { call: "add", on: { attr: "self" }, args: [{ ref: "c1" }] } }, addSound("Voice-0123abcd.mp3")],
  steps: [
    { kind: "play", statements: [addSound("Beep-89abcdef.wav"),
      { do: { call: "play", on: { attr: "self" }, args: [{ call: "FadeOut", args: [{ ref: "c1" }] }],
        kwargs: { run_time: 1 } } }], play: 1, run_time: 1 },
  ],
  duration: 1,
  layout: { order: ["c1"], hidden: [], fixed: {} },
  screen_states: [["c1"], []],
  screen_orders: [["c1"], []],
  sounds: [{ id: "s1", asset: "Voice-0123abcd.mp3", start: 0, gain: -6 },
    { id: "s2", asset: "Beep-89abcdef.wav", start: 0, gain: 0 }],
};

test("sound files are known by their names", () => {
  assert.ok(["a.mp3", "B.WAV", "c.ogg", "d.m4a"].every(isAudio));
  assert.ok(!["a.png", "b.svg", "c.mp3.txt", "d.flac"].some(isAudio));
  assert.deepEqual(planSounds({ sounds: [{ asset: "a.mp3", start: 1 }, { asset: "x.png", start: 0 },
    { asset: "b.wav", start: -1 }] }), [{ asset: "a.mp3", start: 1 }]);
  assert.deepEqual(planSounds({}), []);
});

test("a plan's sounds are audio, and only the sound player fetches them", async () => {
  const assets = planAssets({ ...plan, objects: [circle, sound] });
  assert.equal(assets.get("Voice-0123abcd.mp3"), "audio");
  assert.equal(assets.get("Beep-89abcdef.wav"), "audio");
  const asked = [];
  await loadPlanAssets({ ...plan, objects: [circle, sound] }, async (name) => { asked.push(name); return new Response(""); });
  assert.deepEqual(asked, []);
});

test("add_sound draws nothing and takes no time", async () => {
  const built = await buildObjects(plan);
  const timeline = new Timeline(plan, built);
  await timeline.prepare();
  assert.equal(timeline.duration, 1);
  let frames = 0;
  for (const frame of timeline.frames(15)) frames += frame.count;
  assert.equal(frames, 15);
});
