// Sounds: a scene plan's "sounds" (manimator/plan.py), each an uploaded file that starts at `start` seconds, at `gain`
// decibels (Manim's add_sound), and plays to its end or the scene's. They play along with the picture (SoundPlayer,
// for the editor and live presenting) and go into the videos made in the browser (mixSounds, export.js).
//
//   const sound = new SoundPlayer(fetchAsset);
//   sound.use(plan);                 // gets its files ready
//   sound.play(from, duration);      // from a user's click: browsers let pages make sound only after one
//   sound.stop();

export const AUDIO_EXTENSIONS = [".mp3", ".wav", ".ogg", ".m4a"];

/** Whether an uploaded file's name is a sound file's. */
export const isAudio = (name) => AUDIO_EXTENSIONS.some((ext) => String(name).toLowerCase().endsWith(ext));

/** The plan's sounds that can play: [{ asset, start, gain }]. */
export function planSounds(plan) {
  return (plan?.sounds ?? []).filter((s) => s && isAudio(s.asset) && Number.isFinite(s.start) && s.start >= 0);
}

const amplitude = (gain) => 10 ** ((Number(gain) || 0) / 20);

/** A file's bytes, fetched once per name (stored names carry a hash of the content: a name never changes). */
async function readBytes(fetchAsset, name) {
  const response = await fetchAsset(name);
  if (!response.ok) throw new Error(`${name}: ${response.status}`);
  return response.arrayBuffer();
}

/** All the plan's sounds mixed down to an AudioBuffer as long as the scene (`duration` seconds), or null if it has
 *  none. Offline: no user click needed, and it works in the sandboxed frame too. */
export async function mixSounds(plan, fetchAsset, duration, { sampleRate = 48000, channels = 2 } = {}) {
  const sounds = planSounds(plan).filter((s) => s.start < duration);
  if (!sounds.length || !(duration > 0)) return null;
  if (typeof OfflineAudioContext === "undefined") throw new Error("This browser can't put sound in videos.");
  const length = Math.max(1, Math.ceil(duration * sampleRate));
  const ctx = new OfflineAudioContext(channels, length, sampleRate);
  const buffers = new Map();
  for (const s of sounds) {
    if (!buffers.has(s.asset)) {
      buffers.set(s.asset, readBytes(fetchAsset, s.asset).then((bytes) => ctx.decodeAudioData(bytes)));
    }
  }
  for (const s of sounds) {
    let buffer;
    try {
      buffer = await buffers.get(s.asset);
    } catch (err) {
      throw new Error(`The sound ${s.asset.replace(/-[0-9a-f]{8}(\.\w+)$/, "$1")} can't be played: ${err?.message ?? err}`);
    }
    const source = ctx.createBufferSource();
    source.buffer = buffer;
    const level = ctx.createGain();
    level.gain.value = amplitude(s.gain);
    source.connect(level).connect(ctx.destination);
    source.start(s.start);
  }
  return ctx.startRendering();
}

/** Plays a plan's sounds in step with the picture, on the page's speakers. */
export class SoundPlayer {
  constructor(fetchAsset) {
    this.fetchAsset = fetchAsset;
    this.ctx = null;
    this.sounds = [];
    this.decoded = new Map(); // name -> Promise<AudioBuffer>
    this.playing = []; // the sources started by the last play()
    this.run = 0; // a play() still decoding gives up when a newer play() or stop() came
  }

  context() {
    if (!this.ctx && typeof AudioContext !== "undefined") this.ctx = new AudioContext();
    return this.ctx;
  }

  buffer(name) {
    if (!this.decoded.has(name)) {
      const ctx = this.context();
      const job = ctx ? readBytes(this.fetchAsset, name).then((bytes) => ctx.decodeAudioData(bytes)) : Promise.reject(new Error("no audio"));
      job.catch((err) => {
        console.warn("sound", name, err);
        this.decoded.delete(name); // tried again next time
      });
      this.decoded.set(name, job);
    }
    return this.decoded.get(name);
  }

  /** The plan whose sounds play next; their files are fetched and decoded now, so playing starts on time. */
  use(plan) {
    this.stop();
    this.sounds = planSounds(plan);
    for (const s of this.sounds) this.buffer(s.asset).catch(() => {});
  }

  /** How long each of the plan's sound files is, in seconds, once decoded: Map(name -> seconds). */
  async durations() {
    const out = new Map();
    await Promise.all(this.sounds.map(async (s) => {
      try {
        out.set(s.asset, (await this.buffer(s.asset)).duration);
      } catch {
        // not known
      }
    }));
    return out;
  }

  /** Plays the sounds from `from` seconds into the scene, cut at `duration` (the scene's end). */
  play(from, duration) {
    this.stop();
    if (!this.sounds.length) return;
    const ctx = this.context();
    if (!ctx) return;
    ctx.resume().catch(() => {});
    const run = this.run;
    const begun = ctx.currentTime - from; // the context's time at the scene's 0
    for (const s of this.sounds) {
      if (s.start >= duration) continue;
      this.buffer(s.asset).then((buffer) => {
        if (run !== this.run) return;
        const now = ctx.currentTime;
        const at = begun + s.start; // when it starts, in the context's time
        const into = Math.max(0, now - at); // seconds of it already gone by (it was decoding, or `from` is past it)
        if (into >= buffer.duration) return;
        const source = ctx.createBufferSource();
        source.buffer = buffer;
        const level = ctx.createGain();
        level.gain.value = amplitude(s.gain);
        source.connect(level).connect(ctx.destination);
        source.start(Math.max(now, at), into);
        source.stop(Math.max(now, begun + duration));
        this.playing.push(source);
      }).catch(() => {});
    }
  }

  stop() {
    this.run += 1;
    for (const source of this.playing) {
      try {
        source.stop();
      } catch {
        // never started
      }
    }
    this.playing = [];
  }

  close() {
    this.stop();
    this.ctx?.close().catch(() => {});
    this.ctx = null;
    this.decoded.clear();
  }
}
