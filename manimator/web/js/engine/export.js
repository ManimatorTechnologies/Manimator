// Making the videos in the browser: each scene's frames, exactly as Manim writes them (Timeline.frames), drawn on
// an OffscreenCanvas, encoded with WebCodecs and put in an MP4 (H.264), or a WebM (VP9) where H.264 can't be made.
// A scene with sounds (engine/sound.js) gets them mixed into one track: AAC (or Opus) in an MP4, Opus in a WebM.
//
//   if (!canMakeVideos()) ...;   // "This browser can't make videos..."
//   const video = await makeVideo(plan, "h", { signal, onProgress });   // { blob, type, ext }

import { config, QUALITIES, setQuality } from "./manim/config.js";
import { loadMp4Muxer, loadWebmMuxer } from "./mw/lib.js";
import { BuildCache, buildObjects, loadPlanAssets } from "./plan/build.js";
import { Timeline } from "./scene/timeline.js";
import { mixSounds, planSounds } from "./sound.js";

/** Bits per second for each quality letter. */
export const BITRATES = { l: 1.5e6, m: 4e6, h: 10e6, p: 16e6, k: 35e6 };

// H.264 High profile, at a level for the size and frame rate; then Main and Baseline at that level.
const AVC_LEVELS = { l: "1e", m: "1f", h: "2a", p: "33", k: "34" };
const avcCodecs = (q) => ["6400", "4d00", "4200"].map((profile) => `avc1.${profile}${AVC_LEVELS[q]}`);
const VP9 = ["vp09.00.41.08", "vp09.00.51.08", "vp09.00.10.08"];

export const UNSUPPORTED = "This browser can't make videos. Use Chrome, Edge, Safari or desktop Firefox.";
export const NO_SOUND = "This browser can't put sound in videos. Use Chrome or Edge to render scenes with sounds.";
const AUDIO_BITRATE = 192000;

export function canMakeVideos() {
  return typeof VideoEncoder !== "undefined" && typeof VideoFrame !== "undefined" && typeof OffscreenCanvas !== "undefined";
}

function encoderConfig(q, codec) {
  const { pixel_width: width, pixel_height: height, frame_rate: framerate } = QUALITIES[q];
  const cfg = { codec, width, height, bitrate: BITRATES[q], framerate, latencyMode: "quality" };
  if (codec.startsWith("avc1")) cfg.avc = { format: "avc" };
  return cfg;
}

/** The codec this browser can make at quality `q`: { container: "mp4" | "webm", config } or null. */
export async function chooseCodec(q) {
  if (!canMakeVideos()) return null;
  for (const [container, codecs] of [["mp4", avcCodecs(q)], ["webm", VP9]]) {
    for (const codec of codecs) {
      try {
        const { supported } = await VideoEncoder.isConfigSupported(encoderConfig(q, codec));
        if (supported) return { container, config: encoderConfig(q, codec) };
      } catch {
        // not this one
      }
    }
  }
  return null;
}

/** The qualities this browser can make videos at. */
export async function supportedQualities() {
  const out = {};
  for (const q of Object.keys(QUALITIES)) out[q] = (await chooseCodec(q)) !== null;
  return out;
}

const abortError = () => new DOMException("The video was cancelled.", "AbortError");

// A quick yield to the page (a MessageChannel message, faster than setTimeout's clamp).
const channel = typeof MessageChannel !== "undefined" ? new MessageChannel() : null;
const yieldToPage = () => new Promise((resolve) => {
  if (!channel) {
    setTimeout(resolve, 0);
    return;
  }
  channel.port1.onmessage = () => resolve();
  channel.port2.postMessage(0);
});

/**
 * Makes one scene's video. `plan`: the scene plan; `q`: the quality letter. Options: signal (an AbortSignal),
 * onProgress(fraction, frame), fetchAsset(name) for uploads, cache (a BuildCache to share between scenes).
 * Resolves with { blob, type, ext, frames, seconds }.
 */
export async function makeVideo(plan, q, { signal = null, onProgress = () => {}, fetchAsset, cache = new BuildCache() } = {}) {
  const choice = await chooseCodec(q);
  if (!choice) throw new Error(UNSUPPORTED);
  setQuality(q);
  await loadPlanAssets(plan, fetchAsset);
  const built = await buildObjects(plan, { cache });
  const timeline = new Timeline(plan, built);
  await timeline.prepare();
  if (signal?.aborted) throw abortError();
  // the sound track, as long as the scene (its frames may run a frame longer per step: Manim rounds each step up)
  const audio = planSounds(plan).length ? await mixSounds(plan, fetchAsset, timeline.duration || 1) : null;
  if (signal?.aborted) throw abortError();
  function* pictures() {
    for (const frame of timeline.frames(config.frame_rate)) {
      yield { count: frame.count, draw: (ctx, width, height) => timeline.render(ctx, width, height) };
    }
  }
  return encodeVideo(q, pictures(), { estimate: (timeline.duration || 1) * config.frame_rate, signal, onProgress,
    audio });
}

/** The audio codec for `container` this browser can encode `audio` (an AudioBuffer) with, or null:
 *  { muxer: the muxer's name for it, config: AudioEncoder's }. */
async function chooseAudioCodec(container, audio) {
  if (typeof AudioEncoder === "undefined" || typeof AudioData === "undefined") return null;
  const base = { sampleRate: audio.sampleRate, numberOfChannels: audio.numberOfChannels, bitrate: AUDIO_BITRATE };
  const options = container === "mp4"
    ? [["aac", { ...base, codec: "mp4a.40.2" }], ["opus", { ...base, codec: "opus" }]]
    : [["A_OPUS", { ...base, codec: "opus" }]];
  for (const [muxer, cfg] of options) {
    try {
      if ((await AudioEncoder.isConfigSupported(cfg)).supported) return { muxer, config: cfg };
    } catch {
      // not this one
    }
  }
  return null;
}

/** Encodes `audio` (an AudioBuffer) into the muxer, a tenth of a second at a time. */
async function encodeAudio(audio, codec, muxer, signal) {
  let failure = null;
  const encoder = new AudioEncoder({
    output: (chunk, meta) => muxer.addAudioChunk(chunk, meta),
    error: (e) => { failure = e; },
  });
  encoder.configure(codec.config);
  const { sampleRate, numberOfChannels: channels, length } = audio;
  const piece = Math.round(sampleRate / 10);
  const planes = Array.from({ length: channels }, (_, c) => audio.getChannelData(c));
  try {
    for (let at = 0; at < length; at += piece) {
      const count = Math.min(piece, length - at);
      const data = new Float32Array(count * channels); // planar: each channel's samples in turn
      for (let c = 0; c < channels; c += 1) data.set(planes[c].subarray(at, at + count), c * count);
      const chunk = new AudioData({ format: "f32-planar", sampleRate, numberOfFrames: count,
        numberOfChannels: channels, timestamp: Math.round((at / sampleRate) * 1e6), data });
      encoder.encode(chunk);
      chunk.close();
      while (encoder.encodeQueueSize > 8 && !failure) await new Promise((r) => { encoder.addEventListener("dequeue", r, { once: true }); });
      if (failure) throw failure;
      if (signal?.aborted) throw abortError();
    }
    await encoder.flush();
    if (failure) throw failure;
  } finally {
    if (encoder.state !== "closed") encoder.close();
  }
}

/**
 * Encodes pictures as a video at quality `q`: `pictures` yields { draw(ctx, width, height), count } in order, each
 * drawn once and written `count` times. Options: estimate (frames expected, for progress), signal, onProgress,
 * audio (an AudioBuffer from the video's start: its sound track). Resolves with { blob, type, ext, frames, seconds }.
 */
export async function encodeVideo(q, pictures, { estimate = 1, signal = null, onProgress = () => {}, audio = null } = {}) {
  const choice = await chooseCodec(q);
  if (!choice) throw new Error(UNSUPPORTED);
  setQuality(q);
  const { pixel_width: width, pixel_height: height, frame_rate: fps } = config;
  const mp4 = choice.container === "mp4";
  const sound = audio ? await chooseAudioCodec(choice.container, audio) : null;
  if (audio && !sound) throw new Error(NO_SOUND);
  const lib = await (mp4 ? loadMp4Muxer() : loadWebmMuxer());
  const muxer = new lib.Muxer({
    target: new lib.ArrayBufferTarget(),
    video: mp4 ? { codec: "avc", width, height, frameRate: fps } : { codec: "V_VP9", width, height, frameRate: fps },
    ...(sound ? { audio: { codec: sound.muxer, sampleRate: audio.sampleRate, numberOfChannels: audio.numberOfChannels } } : {}),
    ...(mp4 ? { fastStart: "in-memory", firstTimestampBehavior: "offset" } : {}),
  });
  let failure = null;
  const encoder = new VideoEncoder({
    output: (chunk, meta) => muxer.addVideoChunk(chunk, meta),
    error: (e) => { failure = e; },
  });
  encoder.configure(choice.config);
  const canvas = new OffscreenCanvas(width, height);
  const ctx = canvas.getContext("2d", { alpha: false });
  estimate = Math.max(1, Math.round(estimate));
  const frameUs = 1e6 / fps;
  const keyEvery = fps * 2;
  let index = 0;
  let lastYield = performance.now();
  try {
    for (const frame of pictures) {
      frame.draw(ctx, width, height);
      const picture = new VideoFrame(canvas, { timestamp: Math.round(index * frameUs), duration: Math.round(frameUs) });
      for (let k = 0; k < frame.count; k += 1) {
        const copy = k === 0 ? picture : new VideoFrame(picture, { timestamp: Math.round(index * frameUs) });
        encoder.encode(copy, { keyFrame: index % keyEvery === 0 });
        if (copy !== picture) copy.close();
        index += 1;
        while (encoder.encodeQueueSize > 4 && !failure) await new Promise((r) => { encoder.addEventListener("dequeue", r, { once: true }); });
        if (failure) throw failure;
        if (signal?.aborted) throw abortError();
      }
      picture.close();
      if (performance.now() - lastYield > 30) { // keep the page responsive
        onProgress(Math.min(0.99, index / estimate), index);
        await yieldToPage();
        lastYield = performance.now();
        if (signal?.aborted) throw abortError();
      }
    }
    await encoder.flush();
    if (failure) throw failure;
    if (sound) await encodeAudio(audio, sound, muxer, signal);
    muxer.finalize();
  } finally {
    if (encoder.state !== "closed") encoder.close();
  }
  onProgress(1, index);
  const type = mp4 ? "video/mp4" : "video/webm";
  return { blob: new Blob([muxer.target.buffer], { type }), type, ext: mp4 ? "mp4" : "webm", frames: index, seconds: index / fps };
}
