// The sandboxed frame (web/js/sandboxed.js) answers one request at a time, in order (web/sandbox/main.js), and the
// app stops a frame that takes too long to answer. A request's time starts when the frame gets to it: the first
// scene with a customization loads Python, which can take longer than the requests queued behind it may take.
import { test, mock } from "node:test";
import assert from "node:assert/strict";

const posted = [];
let listener = null;
const frame = {
  removed: false,
  style: {},
  setAttribute() {},
  remove() { this.removed = true; },
  contentWindow: { postMessage: (m) => posted.push(m) },
};
globalThis.window = {
  addEventListener: (type, fn) => { listener = fn; },
  removeEventListener: () => { listener = null; },
};
globalThis.document = { createElement: () => frame, body: { append() {} } };

const { Box } = await import("../../manimator/web/js/sandboxed.js");

const fromFrame = (data) => listener?.({ source: frame.contentWindow, data });
const settle = () => new Promise((resolve) => setImmediate(resolve));

test("a request's time starts once the frame has answered the ones before it", async () => {
  mock.timers.enable({ apis: ["setTimeout"] });
  try {
    const box = new Box();
    fromFrame({ event: "ready" });
    const show = box.call("show", {}, 180000); // loads Python: slow
    const resize = box.call("resize", {}, 20000); // waits behind it
    resize.catch(() => {});
    await settle();
    assert.deepEqual(posted.map((m) => m.op), ["show", "resize"]);

    mock.timers.tick(60000); // Python still loading: the resize's 20 s haven't started
    assert.equal(box.dead, false);
    fromFrame({ id: posted[0].id, ok: true, result: { duration: 2 } });
    assert.deepEqual(await show, { duration: 2 });
    await settle();

    mock.timers.tick(19000);
    assert.equal(box.dead, false);
    mock.timers.tick(2000); // the frame got to the resize and didn't answer within 20 s: stuck
    assert.equal(box.dead, true);
    assert.equal(frame.removed, true);
    await assert.rejects(resize, /stopped responding/);
  } finally {
    mock.timers.reset();
  }
});

test("a frame that never answers is still stopped", async () => {
  mock.timers.enable({ apis: ["setTimeout"] });
  try {
    frame.removed = false;
    const box = new Box();
    fromFrame({ event: "ready" });
    const show = box.call("show", {}, 1000);
    show.catch(() => {});
    await settle();
    mock.timers.tick(1001);
    assert.equal(box.dead, true);
    await assert.rejects(show, /stopped responding/);
  } finally {
    mock.timers.reset();
  }
});
