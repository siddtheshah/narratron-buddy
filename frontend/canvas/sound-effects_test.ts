import { CANVAS_ORIGIN, expect, test } from '../testing/canvas_fixtures';

type EffectsModule = typeof import('/static/generated/canvas/sound-effects.js');
type BeatModule = typeof import('/static/generated/canvas/beat-sync.js');
type Snapshot = import('/static/generated/canvas/music-player.js').MusicPlaybackSnapshot;
type EffectsState = import('/static/generated/canvas/sound-effects.js').SoundEffectsState;
interface VoiceRecord { start: number | null; stops: number; loop: boolean; volume: number }
interface Harness extends Window {
  player: ReturnType<EffectsModule['createSoundEffectsPlayer']>;
  music: Snapshot;
  voices: VoiceRecord[];
}

test.beforeEach(async ({ canvas, page }) => {
  await canvas.serveRoute(CANVAS_ORIGIN + '/effect.mp3', route => route.fulfill({ body: Buffer.from([2]) }));
  await canvas.serveRoute(CANVAS_ORIGIN + '/music.mp3', route => route.fulfill({ body: Buffer.from([1]) }));
  await canvas.mount({ html: '<p>Sound effects harness</p>' });
  await page.evaluate(async () => {
    const module = await window.__importModule<EffectsModule>('/static/generated/canvas/sound-effects.js');
    const win = window as unknown as Harness;
    win.voices = [];
    win.music = { track: null, playing: false, muted: false, volume: 0.5, position: 0, playbackRate: 1 };
    const sampleRate = 10000;
    const pulse = new Float32Array(sampleRate * 12);
    for (let beat = 1000; beat < pulse.length; beat += 5000) {
      for (let i = beat; i < beat + 100; i++) pulse[i] = 0.9;
    }
    const context = {
      currentTime: 10, state: 'running', destination: {},
      decodeAudioData: async (bytes: ArrayBuffer) => ({
        sampleRate, length: new Uint8Array(bytes)[0] === 1 ? pulse.length : 2000,
        getChannelData: () => pulse,
      }),
      createGain: () => ({
        gain: { value: 1, setTargetAtTime(value: number) { this.value = value; } },
        connect() { return this; }, disconnect() {},
      }),
      createBufferSource: () => {
        const record: VoiceRecord = { start: null, stops: 0, loop: false, volume: 0 };
        win.voices.push(record);
        return {
          buffer: null, loop: false, onended: null,
          connect(gain: GainNode) { record.volume = gain.gain.value; return gain; },
          start(time = 10) { record.start = time; record.loop = this.loop; },
          stop() { record.stops++; }, disconnect() {},
        };
      },
      close: async () => {}, resume: async () => {},
    } as unknown as AudioContext;
    win.player = module.createSoundEffectsPlayer({ getMusic: () => win.music, createContext: () => context });
  });
});

test('pulse analysis estimates phase and tempo and rejects silence/weak evidence', async ({ page }) => {
  const result = await page.evaluate(async () => {
    const { estimateBeatGrid, nextBeatDelay } = await window.__importModule<BeatModule>('/static/generated/canvas/beat-sync.js');
    const samples = new Float32Array(10000 * 12);
    for (let beat = 1000; beat < samples.length; beat += 5000) samples.fill(1, beat, beat + 100);
    const grid = estimateBeatGrid(samples, 10000);
    return {
      grid,
      delay: nextBeatDelay(grid, 0.28),
      doubleSpeedDelay: nextBeatDelay(grid, 0.28, 2),
      silent: estimateBeatGrid(new Float32Array(10000 * 8), 10000),
      short: estimateBeatGrid(samples.subarray(0, 1000), 10000),
      weak: nextBeatDelay({ period: 0.5, phase: 0, confidence: 0.1 }, 0.2),
      bounded: nextBeatDelay({ period: 1, phase: 0, confidence: 1 }, 0.01),
    };
  });
  expect(result.grid!.period).toBeCloseTo(0.5, 2);
  expect(result.grid!.phase).toBeCloseTo(0.1, 2);
  expect(result.delay).toBeCloseTo(0.32, 2);
  expect(result.doubleSpeedDelay).toBeCloseTo(0.16, 2);
  expect(result.silent).toBeNull();
  expect(result.short).toBeNull();
  expect(result.weak).toBe(0);
  expect(result.bounded).toBe(0);
});

async function apply(page: import('@playwright/test').Page, state: EffectsState): Promise<void> {
  await page.evaluate(payload => (window as unknown as Harness).player.apply(payload), state);
}

function effect(id: string, loop = false): EffectsState {
  const event = { id, url: '/effect.mp3', loop, created_at: Date.now() / 1000, expires_at: loop ? null : Date.now() / 1000 + 30 };
  return { epoch: 'session', revision: 1, events: loop ? [] : [event], loop: loop ? event : null };
}

test('no music plays immediately once and expired/late one-shots never replay', async ({ page }) => {
  const state = effect('bell');
  await apply(page, state);
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices[0]?.start)).toBe(10);
  await apply(page, state);
  expect(await page.evaluate(() => (window as unknown as Harness).voices.length)).toBe(1);
  const stale = effect('old');
  await apply(page, { ...stale, events: stale.events.map(event => ({ ...event, created_at: 1, expires_at: 2 })) });
  expect(await page.evaluate(() => (window as unknown as Harness).voices.length)).toBe(1);
});

test('audible music aligns to a detected beat using actual local track position', async ({ page }) => {
  await page.evaluate(() => {
    const win = window as unknown as Harness;
    win.music = { ...win.music, track: '/music.mp3', playing: true, position: 0.28 };
  });
  await apply(page, effect('bell'));
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices[0]?.start)).toBeCloseTo(10.32, 2);
  await page.evaluate(() => {
    const win = window as unknown as Harness;
    win.music = { ...win.music, playing: false };
  });
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices[0]?.stops)).toBe(1);
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices[1]?.start)).toBe(10);
});

test('loop replacement, stale snapshots, mute and teardown stop the right voices', async ({ page }) => {
  await apply(page, effect('rain', true));
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices[0]?.loop)).toBe(true);
  const wind = { ...effect('wind', true), revision: 2 };
  await apply(page, wind);
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices[0]?.stops)).toBe(1);
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices[1]?.start)).toBe(10);
  await apply(page, { epoch: 'session', revision: 3, events: [], loop: null });
  await apply(page, wind); // Delayed older request must not restart the loop.
  expect(await page.evaluate(() => (window as unknown as Harness).voices.length)).toBe(2);
  await page.evaluate(() => {
    const win = window as unknown as Harness;
    win.music = { ...win.music, muted: true };
  });
  await apply(page, { ...effect('muted', true), revision: 4 });
  expect(await page.evaluate(() => (window as unknown as Harness).voices.length)).toBe(2);
  await page.evaluate(() => {
    const win = window as unknown as Harness;
    win.music = { ...win.music, muted: false };
  });
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices.length)).toBe(3);
  await page.evaluate(() => (window as unknown as Harness).player.destroy());
  expect(await page.evaluate(() => (window as unknown as Harness).voices[2].stops)).toBe(1);
});

test('a new audio-state epoch stops old loops and accepts fresh lower revisions', async ({ page }) => {
  await apply(page, { ...effect('old', true), revision: 8 });
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices[0]?.start)).toBe(10);
  await apply(page, { epoch: 'reset', revision: 0, events: [], loop: null });
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices[0]?.stops)).toBe(1);
  await apply(page, { ...effect('new'), epoch: 'reset' });
  await expect.poll(() => page.evaluate(() => (window as unknown as Harness).voices[1]?.start)).toBe(10);
  await apply(page, { ...effect('old', true), revision: 9 });
  expect(await page.evaluate(() => (window as unknown as Harness).voices.length)).toBe(2);
});
