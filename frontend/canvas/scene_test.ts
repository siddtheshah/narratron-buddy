import fs from 'node:fs';
import path from 'node:path';
import type { WebSocketRoute } from '@playwright/test';
import { REPO_ROOT, expect, test } from '../testing/canvas_fixtures';

type SceneModule = typeof import('/static/generated/canvas/scene.js');
type SpeechReplayModule = typeof import('/static/generated/canvas/speech-replay.js');
type SceneSpeechState = import('/static/generated/canvas/scene.js').SceneSpeechState;

interface MockAudioRecord {
  src: string;
  paused: boolean;
  ended: boolean;
  onended: (() => void) | null;
  onerror: (() => void) | null;
}

interface AudioTrackingWindow extends Window {
  __playedAudio: MockAudioRecord[];
  __audioConstructorCalls: number;
}

const SCENE_MODULE_URL = '/static/generated/canvas/scene.js';
const SPEECH_REPLAY_MODULE_URL = '/static/generated/canvas/speech-replay.js';

function installMockAudioScript(): string {
  return `
    window.__playedAudio = [];
    window.__audioConstructorCalls = 0;
    window.Audio = class MockAudio {
      constructor(src = '') {
        window.__audioConstructorCalls += 1;
        this.src = src;
        this.paused = true;
        this.ended = false;
        this.muted = false;
        this.volume = 1;
        this.currentTime = 0;
        this.readyState = 0;
        this.onended = null;
        this.onerror = null;
        this._listeners = new Map();
        if (src) {
          window.__playedAudio.push(this);
        }
      }
      addEventListener(type, fn) {
        const list = this._listeners.get(type) || [];
        list.push(fn);
        this._listeners.set(type, list);
      }
      removeEventListener(type, fn) {
        const list = this._listeners.get(type) || [];
        this._listeners.set(type, list.filter((item) => item !== fn));
      }
      play() {
        this.paused = false;
        return Promise.resolve();
      }
      pause() {
        this.paused = true;
      }
      triggerEnded() {
        this.ended = true;
        this.paused = true;
        if (typeof this.onended === 'function') this.onended();
      }
    };
  `;
}

test('scene module handles generation-aware speech, captions, and replay', async ({
  canvas,
  page,
}) => {
  await page.addInitScript({ content: installMockAudioScript() });
  await canvas.mount({
    html: '<div id="narration-pane"></div><button id="replay-btn" type="button"></button>',
  });

  const result = await page.evaluate(
    async ({ sceneUrl, replayUrl }) => {
      const sceneMod = await window.__importModule<SceneModule>(sceneUrl);
      const replayMod = await window.__importModule<SpeechReplayModule>(replayUrl);

      const overlay = document.getElementById('narration-pane') as HTMLElement;
      const replayBtn = document.getElementById('replay-btn') as HTMLButtonElement;
      const states: SceneSpeechState[] = [];
      let audioAllowed = true;

      const scene = sceneMod.createCanvasScene({
        narrationPane: {
          element: overlay,
          prepare: (caption) => {
            caption.tabIndex = 0;
          },
        },
        resolveUrl: (url) => `${url}?token=1`,
        audioEnabled: () => audioAllowed,
        onSpeechStateChange: (state) => {
          states.push(state);
          replayMod.updateSpeechReplayButtonUI(replayBtn, state);
        },
      });

      // Future-generation clip stays queued until generation 2 commits.
      scene.enqueueSceneSpeech('/future.mp3', 2);
      scene.updateSceneDialogue([], 'Opening curtain', null, 1);
      const beforeCommit = (window as unknown as AudioTrackingWindow).__playedAudio.length;

      // Committing generation 2 starts the queued clip and renders dialogue + narration.
      scene.updateSceneDialogue(
        [
          {
            speaker: 'Guide',
            text: 'Welcome',
            kind: 'thought',
            spans: [{ text: 'Welcome', color: 'rgb(255, 0, 0)', font: 'fantasy', effect: 'wave' }],
          },
        ],
        'Second scene',
        [{ text: 'Second scene', effect: 'glow' }],
        2,
      );
      const afterCommit = (window as unknown as AudioTrackingWindow).__playedAudio.length;
      const firstClipSrc = (window as unknown as AudioTrackingWindow).__playedAudio[0].src;
      const captionEl = overlay.querySelector<HTMLElement>('.scene-description');
      const bubbleEl = overlay.querySelector<HTMLElement>('.scene-dialogue-bubble');
      const captionText = captionEl?.textContent;
      const captionTabIndex = captionEl?.tabIndex;
      const bubbleIsThought = bubbleEl?.classList.contains('thought');
      const speakerText = bubbleEl?.querySelector('.scene-dialogue-speaker')?.textContent;

      // Older generation clip is ignored.
      scene.enqueueSceneSpeech('/stale.mp3', 1);
      const afterStale = (window as unknown as AudioTrackingWindow).__playedAudio.length;

      // Silencing blocks additional clips in generation 2 until replay or generation 3.
      scene.stopSceneSpeech();
      const pausedOnStop = (window as unknown as AudioTrackingWindow).__playedAudio[0].paused;
      const clearedSrcOnStop = (window as unknown as AudioTrackingWindow).__playedAudio[0].src;
      scene.enqueueSceneSpeech('/same-gen-after-stop.mp3', 2);
      const afterSameGen = (window as unknown as AudioTrackingWindow).__playedAudio.length;

      scene.replayLatestSpeech();
      const playedList = (window as unknown as AudioTrackingWindow).__playedAudio as Array<
        MockAudioRecord & { triggerEnded?: () => void }
      >;
      playedList[1]?.triggerEnded?.();
      const afterReplay = playedList.length;

      // Muted state suppresses playback but keeps latest speech available for later replay.
      audioAllowed = false;
      scene.stopSceneSpeech();
      scene.enqueueSceneSpeech('/muted-gen3.mp3', 3);
      scene.updateSceneDialogue([], 'Muted scene', null, 3);
      const afterMuted = (window as unknown as AudioTrackingWindow).__playedAudio.length;
      const hasLatestWhileMuted = scene.hasLatestSpeech();

      audioAllowed = true;
      scene.replayLatestSpeech();
      const afterUnmutedReplay = (window as unknown as AudioTrackingWindow).__playedAudio.length;

      return {
        beforeCommit,
        afterCommit,
        afterStale,
        pausedOnStop,
        clearedSrcOnStop,
        afterSameGen,
        afterReplay,
        afterMuted,
        hasLatestWhileMuted,
        afterUnmutedReplay,
        firstClipSrc,
        lastClipSrc: (window as unknown as AudioTrackingWindow).__playedAudio.at(-1)?.src,
        captionText,
        captionTabIndex,
        bubbleIsThought,
        speakerText,
        replayBtnDisabled: replayBtn.disabled,
        replayBtnPlaying: replayBtn.classList.contains('playing'),
        stateCount: states.length,
      };
    },
    { sceneUrl: SCENE_MODULE_URL, replayUrl: SPEECH_REPLAY_MODULE_URL },
  );

  expect(result.beforeCommit).toBe(0);
  expect(result.afterCommit).toBe(1);
  expect(result.afterStale).toBe(1);
  expect(result.pausedOnStop).toBe(true);
  expect(result.clearedSrcOnStop).toBe('');
  expect(result.afterSameGen).toBe(1);
  expect(result.afterReplay).toBe(3);
  expect(result.afterMuted).toBe(3);
  expect(result.hasLatestWhileMuted).toBe(true);
  expect(result.afterUnmutedReplay).toBe(4);
  expect(result.firstClipSrc).toBe('/future.mp3?token=1');
  expect(result.lastClipSrc).toBe('/muted-gen3.mp3?token=1');
  expect(result.captionText).toBe('Second scene');
  expect(result.captionTabIndex).toBe(0);
  expect(result.bubbleIsThought).toBe(true);
  expect(result.speakerText).toBe('Guide');
  expect(result.replayBtnDisabled).toBe(false);
  expect(result.replayBtnPlaying).toBe(true);
  expect(result.stateCount).toBeGreaterThan(0);
});

test('speech replay controls handle button clicks, pointer propagation, and 1s VAD speech interruption', async ({
  canvas,
  page,
}) => {
  await canvas.mount({
    html: '<div id="outer"><button id="latest-speech-replay-btn" type="button" disabled></button></div>',
  });

  const outcome = await page.evaluate(async (replayUrl: string) => {
    const { createSpeechReplayControls } = await window.__importModule<SpeechReplayModule>(replayUrl);
    const btn = document.getElementById('latest-speech-replay-btn') as HTMLButtonElement;
    const outer = document.getElementById('outer') as HTMLElement;

    let replayCount = 0;
    let stopCount = 0;
    let outerPointerDowns = 0;
    let micMode = 'toggle';

    outer.addEventListener('pointerdown', () => {
      outerPointerDowns += 1;
    });

    const controls = createSpeechReplayControls({
      replayButton: btn,
      replayLatestSpeech: () => {
        replayCount += 1;
      },
      stopSceneSpeech: () => {
        stopCount += 1;
      },
      getMicMode: () => micMode,
      vadInterruptDelayMs: 120,
    });

    controls.updateButtonState({ hasLatestSpeech: false, playing: false });
    const disabledInitially = btn.disabled;
    const titleInitially = btn.title;

    controls.updateButtonState({ hasLatestSpeech: true, playing: true });
    const enabledAfterSpeech = !btn.disabled;
    const titleWhilePlaying = btn.title;
    const hasPlayingClass = btn.classList.contains('playing');

    btn.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
    btn.click();

    // VAD start followed by vadstop before timeout must NOT interrupt speech.
    window.dispatchEvent(new Event('vadstart'));
    await new Promise((resolve) => window.setTimeout(resolve, 60));
    window.dispatchEvent(new Event('vadstop'));
    await new Promise((resolve) => window.setTimeout(resolve, 100));
    const stopCountAfterBriefVad = stopCount;

    // Sustained VAD speech in push-to-talk mode must NOT interrupt speech.
    micMode = 'push-to-talk';
    window.dispatchEvent(new Event('narratron:speech-start'));
    await new Promise((resolve) => window.setTimeout(resolve, 160));
    const stopCountInPushToTalk = stopCount;
    window.dispatchEvent(new Event('narratron:speech-end'));

    // Sustained VAD speech in toggle mode interrupts after delay.
    micMode = 'toggle';
    window.dispatchEvent(new Event('vadstart'));
    await new Promise((resolve) => window.setTimeout(resolve, 180));
    const stopCountAfterSustainedVad = stopCount;

    controls.dispose();

    return {
      disabledInitially,
      titleInitially,
      enabledAfterSpeech,
      titleWhilePlaying,
      hasPlayingClass,
      outerPointerDowns,
      replayCount,
      stopCountAfterBriefVad,
      stopCountInPushToTalk,
      stopCountAfterSustainedVad,
    };
  }, SPEECH_REPLAY_MODULE_URL);

  expect(outcome.disabledInitially).toBe(true);
  expect(outcome.titleInitially).toBe('No speech to replay');
  expect(outcome.enabledAfterSpeech).toBe(true);
  expect(outcome.titleWhilePlaying).toBe('Replaying latest speech… (click to restart)');
  expect(outcome.hasPlayingClass).toBe(true);
  expect(outcome.outerPointerDowns).toBe(0);
  expect(outcome.replayCount).toBe(1);
  expect(outcome.stopCountAfterBriefVad).toBe(0);
  expect(outcome.stopCountInPushToTalk).toBe(0);
  expect(outcome.stopCountAfterSustainedVad).toBe(1);
});

test('canvas.html wires push-to-talk, orator text command, VAD 1s interruption, mute, and replay button to scene speech', async ({
  canvas,
  page,
}) => {
  await page.addInitScript({ content: installMockAudioScript() });

  let stateSocket: WebSocketRoute | null = null;
  await canvas.openCanvas({
    isOrator: true,
    localStorage: {
      narratron_mic_mode: 'push-to-talk',
      narratron_music_muted: 'false',
    },
    apiRoutes: {
      '/api/latest': {
        latest: '',
        time: 1,
        viewer_collab_enabled: true,
        scene_dialogue: [{ speaker: 'Narrator', text: 'A lantern flickers.', kind: 'speech' }],
        narration: 'In the courtyard',
        committed_scene_speech_generation: 1,
      },
    },
    onWebSocket: (ws) => {
      if (new URL(ws.url()).pathname === '/ws/canvas-state') {
        stateSocket = ws;
        ws.send(JSON.stringify({ type: 'state_ready' }));
      }
    },
  });

  await expect.poll(() => stateSocket !== null).toBe(true);
  const replayBtn = page.locator('#latest-speech-replay-btn');
  await expect(replayBtn).toBeDisabled();

  // Trigger speech playback via state socket.
  stateSocket!.send(
    JSON.stringify({
      type: 'scene_speech_ready',
      audio_url: '/speech/gen1-a.mp3',
      speech_generation: 1,
    }),
  );

  await expect(replayBtn).toBeEnabled();
  await expect(replayBtn).toHaveClass(/playing/);
  expect(await page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio.length)).toBe(1);
  expect(await page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio[0].paused)).toBe(false);

  // 1. Push-to-talk mic press interrupts active speech playback.
  await page.locator('#agent-connect-btn').dispatchEvent('pointerdown', { button: 0, pointerId: 1 });
  await expect(replayBtn).not.toHaveClass(/playing/);
  expect(await page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio[0].paused)).toBe(true);
  await page.locator('#agent-connect-btn').dispatchEvent('pointerup', { button: 0, pointerId: 1 });

  // Replay latest speech restarts playback.
  await replayBtn.click();
  await expect(replayBtn).toHaveClass(/playing/);
  expect(await page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio.length)).toBe(2);
  expect(await page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio[1].paused)).toBe(false);

  // 2. Opening orator text command (default Ctrl+Space) interrupts active speech playback.
  await page.keyboard.press('Control+Space');
  await expect(page.locator('#orator-command-overlay')).toHaveClass(/active/);
  await expect(replayBtn).not.toHaveClass(/playing/);
  expect(await page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio[1].paused)).toBe(true);
  await page.keyboard.press('Escape');

  // Replay again for mute test.
  await replayBtn.click();
  await expect(replayBtn).toHaveClass(/playing/);
  expect(await page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio.length)).toBe(3);

  // 3. Muting interrupts active speech playback.
  await page.locator('#music-mute-btn').click();
  await expect(replayBtn).not.toHaveClass(/playing/);
  expect(await page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio[2].paused)).toBe(true);
});

test('canvas.html VAD 1000ms interruption stops active speech in toggle mic mode', async ({
  canvas,
  page,
}) => {
  await page.addInitScript({ content: installMockAudioScript() });

  let stateSocket: WebSocketRoute | null = null;
  await canvas.openCanvas({
    isOrator: true,
    localStorage: {
      narratron_mic_mode: 'toggle',
      narratron_music_muted: 'false',
    },
    apiRoutes: {
      '/api/latest': {
        latest: '',
        time: 1,
        viewer_collab_enabled: true,
        scene_dialogue: [{ speaker: 'Narrator', text: 'The gates open.', kind: 'speech' }],
        narration: 'At the gates',
        committed_scene_speech_generation: 1,
      },
    },
    onWebSocket: (ws) => {
      if (new URL(ws.url()).pathname === '/ws/canvas-state') {
        stateSocket = ws;
        ws.send(JSON.stringify({ type: 'state_ready' }));
      }
    },
  });

  await expect.poll(() => stateSocket !== null).toBe(true);
  stateSocket!.send(
    JSON.stringify({
      type: 'scene_speech_ready',
      audio_url: '/speech/vad-test.mp3',
      speech_generation: 1,
    }),
  );

  const replayBtn = page.locator('#latest-speech-replay-btn');
  await expect(replayBtn).toHaveClass(/playing/);

  // Dispatch vadstart and verify it does NOT stop immediately, then stops after 1000ms.
  await page.evaluate(() => {
    window.dispatchEvent(new Event('vadstart'));
  });
  await page.waitForTimeout(300);
  await expect(replayBtn).toHaveClass(/playing/);

  await expect(replayBtn).not.toHaveClass(/playing/, { timeout: 2500 });
  expect(await page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio[0].paused)).toBe(true);
});

function createTestWavDataUrl(durationSeconds = 1.5, frequencyHz = 440): string {
  const sampleRate = 8000;
  const numSamples = Math.floor(sampleRate * durationSeconds);
  const dataSize = numSamples * 2;
  const buffer = Buffer.alloc(44 + dataSize);
  buffer.write('RIFF', 0);
  buffer.writeUInt32LE(36 + dataSize, 4);
  buffer.write('WAVE', 8);
  buffer.write('fmt ', 12);
  buffer.writeUInt32LE(16, 16);
  buffer.writeUInt16LE(1, 20);
  buffer.writeUInt16LE(1, 22);
  buffer.writeUInt32LE(sampleRate, 24);
  buffer.writeUInt32LE(sampleRate * 2, 28);
  buffer.writeUInt16LE(2, 32);
  buffer.writeUInt16LE(16, 34);
  buffer.write('data', 36);
  buffer.writeUInt32LE(dataSize, 40);
  for (let i = 0; i < numSamples; i += 1) {
    const sample = Math.round(Math.sin((2 * Math.PI * frequencyHz * i) / sampleRate) * 8000);
    buffer.writeInt16LE(sample, 44 + i * 2);
  }
  return `data:audio/wav;base64,${buffer.toString('base64')}`;
}

test('canvas.html mixes incoming voice narration with playing music without interrupting music', async ({
  canvas,
  page,
}) => {
  interface RealAudioRecord {
    readonly audio: HTMLAudioElement;
    playCalls: number;
    pauseCalls: number;
  }
  interface RealAudioWindow extends Window {
    __realAudios: RealAudioRecord[];
  }

  const musicMp3 = await fs.promises.readFile(
    path.join(REPO_ROOT, 'testing', 'testcases', 'music', 'music_test.mp3'),
  );
  const speechDataUrl = createTestWavDataUrl(1.5);

  await page.addInitScript(() => {
    const win = window as unknown as RealAudioWindow;
    win.__realAudios = [];
    const NativeAudio = window.Audio;
    const origPause = NativeAudio.prototype.pause;
    const origPlay = NativeAudio.prototype.play;

    window.Audio = function (this: HTMLAudioElement, ...args: [string?]): HTMLAudioElement {
      const audio = new NativeAudio(...args);
      const record: RealAudioRecord = { audio, playCalls: 0, pauseCalls: 0 };
      win.__realAudios.push(record);
      audio.play = function (): Promise<void> {
        record.playCalls += 1;
        return origPlay.call(this);
      };
      audio.pause = function (): void {
        record.pauseCalls += 1;
        return origPause.call(this);
      };
      return audio;
    } as unknown as typeof Audio;
  });

  await canvas.serveRoute('/audio/music_test.mp3', async (route) => {
    await route.fulfill({ status: 200, contentType: 'audio/mpeg', body: musicMp3 });
  });

  let stateSocket: WebSocketRoute | null = null;
  let latestPayload: Record<string, unknown> = {
    latest: '',
    time: 1,
    narration: 'The tavern settles into a quiet melody.',
    committed_scene_speech_generation: 1,
  };

  await canvas.openCanvas({
    isOrator: true,
    localStorage: {
      narratron_music_muted: 'false',
    },
    apiRoutes: {
      '/api/latest': async (route) => {
        await route.fulfill({ json: latestPayload });
      },
    },
    onWebSocket: (ws) => {
      if (new URL(ws.url()).pathname === '/ws/canvas-state') {
        stateSocket = ws;
        ws.send(JSON.stringify({ type: 'state_ready' }));
      }
    },
  });

  await expect.poll(() => stateSocket !== null).toBe(true);

  // Grant browser autoplay activation before starting music.
  await page.locator('#image-container').click();

  latestPayload = {
    ...latestPayload,
    time: 2,
    music: {
      music_id: 'tavern',
      tracks: ['/audio/music_test.mp3'],
      time: 2,
      paused: false,
    },
  };
  stateSocket!.send(JSON.stringify({ type: 'state_changed', domains: ['latest'] }));

  await expect(page.locator('#music-status')).toHaveText('🎵 tavern');
  await page.waitForFunction(() => {
    const win = window as unknown as RealAudioWindow;
    const music = win.__realAudios.find((r) => r.audio.src.includes('/audio/music_test.mp3'));
    return Boolean(
      music &&
        !music.audio.paused &&
        !music.audio.muted &&
        music.audio.volume > 0 &&
        music.audio.currentTime > 0.1,
    );
  });

  const musicTimeBeforeSpeech = await page.evaluate(() => {
    const win = window as unknown as RealAudioWindow;
    const music = win.__realAudios.find((r) => r.audio.src.includes('/audio/music_test.mp3'));
    return music ? music.audio.currentTime : 0;
  });

  // Deliver voice narration while music is actively playing.
  stateSocket!.send(
    JSON.stringify({
      type: 'scene_speech_ready',
      audio_url: speechDataUrl,
      speech_generation: 1,
    }),
  );

  await expect(page.locator('#latest-speech-replay-btn')).toHaveClass(/playing/);

  // Both music and voice narration play concurrently without interrupting music.
  await page.waitForFunction((prevMusicTime: number) => {
    const win = window as unknown as RealAudioWindow;
    const music = win.__realAudios.find((r) => r.audio.src.includes('/audio/music_test.mp3'));
    const speech = win.__realAudios.find((r) => r.audio.src.startsWith('data:audio/wav;base64,'));
    return Boolean(
      music &&
        speech &&
        !speech.audio.paused &&
        !speech.audio.muted &&
        speech.audio.volume > 0 &&
        speech.audio.currentTime > 0.1 &&
        !music.audio.paused &&
        !music.audio.muted &&
        music.audio.volume > 0 &&
        music.audio.currentTime > prevMusicTime,
    );
  }, musicTimeBeforeSpeech);

  const duringSpeech = await page.evaluate(() => {
    const win = window as unknown as RealAudioWindow;
    const music = win.__realAudios.find((r) => r.audio.src.includes('/audio/music_test.mp3'))!;
    const speech = win.__realAudios.find((r) => r.audio.src.startsWith('data:audio/wav;base64,'))!;
    return {
      musicPaused: music.audio.paused,
      musicMuted: music.audio.muted,
      musicPauseCalls: music.pauseCalls,
      musicCurrentTime: music.audio.currentTime,
      speechPaused: speech.audio.paused,
      speechMuted: speech.audio.muted,
      speechVolume: speech.audio.volume,
    };
  });

  expect(duringSpeech.musicPaused).toBe(false);
  expect(duringSpeech.musicMuted).toBe(false);
  expect(duringSpeech.musicPauseCalls).toBe(0);
  expect(duringSpeech.musicCurrentTime).toBeGreaterThan(musicTimeBeforeSpeech);
  expect(duringSpeech.speechPaused).toBe(false);
  expect(duringSpeech.speechMuted).toBe(false);
  expect(duringSpeech.speechVolume).toBe(1);

  // Advancing to a new scene generation stops older speech without interrupting music.
  latestPayload = {
    ...latestPayload,
    time: 3,
    narration: 'The door creaks open.',
    committed_scene_speech_generation: 2,
  };
  stateSocket!.send(JSON.stringify({ type: 'state_changed', domains: ['latest'] }));
  await expect(page.locator('#latest-speech-replay-btn')).not.toHaveClass(/playing/);

  const afterSpeechAdvance = await page.evaluate(() => {
    const win = window as unknown as RealAudioWindow;
    const music = win.__realAudios.find((r) => r.audio.src.includes('/audio/music_test.mp3'))!;
    return {
      musicPaused: music.audio.paused,
      musicPauseCalls: music.pauseCalls,
      musicCurrentTime: music.audio.currentTime,
    };
  });
  expect(afterSpeechAdvance.musicPaused).toBe(false);
  expect(afterSpeechAdvance.musicPauseCalls).toBe(0);
  expect(afterSpeechAdvance.musicCurrentTime).toBeGreaterThanOrEqual(duringSpeech.musicCurrentTime);
});

test('canvas plays narration, sound effect, and dialogue strictly in delivered order', async ({
  canvas,
  page,
}) => {
  await page.addInitScript({ content: installMockAudioScript() });

  let stateSocket: WebSocketRoute | null = null;
  let latestPayload: Record<string, unknown> = {
    latest: '',
    time: 1,
    viewer_collab_enabled: true,
    scene_dialogue: [{ speaker: 'Mara', text: 'We are trapped!', kind: 'speech' }],
    narration: 'The iron gate crashes down behind you.',
    committed_scene_speech_generation: 1,
  };

  await canvas.openCanvas({
    isOrator: true,
    localStorage: {
      narratron_music_muted: 'false',
    },
    apiRoutes: {
      '/api/latest': async (route) => {
        await route.fulfill({ json: latestPayload });
      },
    },
    onWebSocket: (ws) => {
      if (new URL(ws.url()).pathname === '/ws/canvas-state') {
        stateSocket = ws;
        ws.send(JSON.stringify({ type: 'state_ready' }));
      }
    },
  });

  await expect.poll(() => stateSocket !== null).toBe(true);

  // Scene 1: narration -> sound effect -> dialogue (before_dialogue placement).
  stateSocket!.send(
    JSON.stringify({
      type: 'scene_speech_ready',
      speaker: 'Narrator',
      audio_url: '/speech/gen1-narration.mp3',
      speech_generation: 1,
    }),
  );
  stateSocket!.send(
    JSON.stringify({
      type: 'scene_speech_ready',
      kind: 'sound_effect',
      speaker: 'Sound Effect',
      sound_effect: 'heavy iron gate slamming shut',
      audio_url: '/speech/gen1-sfx.mp3',
      speech_generation: 1,
    }),
  );
  stateSocket!.send(
    JSON.stringify({
      type: 'scene_speech_ready',
      speaker: 'Mara',
      audio_url: '/speech/gen1-dialogue.mp3',
      speech_generation: 1,
    }),
  );

  // Advance through each clip sequentially via onended.
  await expect
    .poll(() => page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio.map((a) => a.src)))
    .toEqual(['/speech/gen1-narration.mp3']);

  await page.evaluate(() => {
    const audios = (window as unknown as AudioTrackingWindow).__playedAudio;
    audios[0].onended?.();
  });
  await expect
    .poll(() => page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio.map((a) => a.src)))
    .toEqual(['/speech/gen1-narration.mp3', '/speech/gen1-sfx.mp3']);

  await page.evaluate(() => {
    const audios = (window as unknown as AudioTrackingWindow).__playedAudio;
    audios[1].onended?.();
  });
  await expect
    .poll(() => page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio.map((a) => a.src)))
    .toEqual(['/speech/gen1-narration.mp3', '/speech/gen1-sfx.mp3', '/speech/gen1-dialogue.mp3']);

  // Scene 2: narration -> dialogue -> sound effect (after_dialogue placement).
  latestPayload = {
    ...latestPayload,
    time: 2,
    narration: 'Storm clouds gather over the spire.',
    scene_dialogue: [{ speaker: 'Mara', text: 'Watch the sky.', kind: 'speech' }],
    committed_scene_speech_generation: 2,
  };
  stateSocket!.send(JSON.stringify({ type: 'state_changed', domains: ['latest'] }));
  stateSocket!.send(
    JSON.stringify({
      type: 'scene_speech_ready',
      speaker: 'Narrator',
      audio_url: '/speech/gen2-narration.mp3',
      speech_generation: 2,
    }),
  );
  stateSocket!.send(
    JSON.stringify({
      type: 'scene_speech_ready',
      speaker: 'Mara',
      audio_url: '/speech/gen2-dialogue.mp3',
      speech_generation: 2,
    }),
  );
  stateSocket!.send(
    JSON.stringify({
      type: 'scene_speech_ready',
      kind: 'sound_effect',
      speaker: 'Sound Effect',
      sound_effect: 'distant thunder crack',
      audio_url: '/speech/gen2-sfx.mp3',
      speech_generation: 2,
    }),
  );

  await expect
    .poll(() => page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio.slice(3).map((a) => a.src)))
    .toEqual(['/speech/gen2-narration.mp3']);

  await page.evaluate(() => {
    const audios = (window as unknown as AudioTrackingWindow).__playedAudio;
    audios[3].onended?.();
  });
  await expect
    .poll(() => page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio.slice(3).map((a) => a.src)))
    .toEqual(['/speech/gen2-narration.mp3', '/speech/gen2-dialogue.mp3']);

  await page.evaluate(() => {
    const audios = (window as unknown as AudioTrackingWindow).__playedAudio;
    audios[4].onended?.();
  });
  await expect
    .poll(() => page.evaluate(() => (window as unknown as AudioTrackingWindow).__playedAudio.slice(3).map((a) => a.src)))
    .toEqual(['/speech/gen2-narration.mp3', '/speech/gen2-dialogue.mp3', '/speech/gen2-sfx.mp3']);
});

test('canvas narration and dialogue text positions remain stable throughout multi-line reveal', async ({
  canvas,
  page,
}) => {
  await page.setViewportSize({ width: 900, height: 700 });

  const longSentence =
    'Hold the northern barricade until the signal lanterns flare across the harbor wall and the ferry clears the outer breakwater stones.';
  const secondLine = 'The storm is breaking!';

  let stateSocket: WebSocketRoute | null = null;
  let latestPayload: Record<string, unknown> = {
    latest: '',
    time: 1,
    viewer_collab_enabled: true,
    narration: '',
    scene_dialogue: [],
    committed_scene_speech_generation: 1,
  };

  await canvas.openCanvas({
    isOrator: true,
    apiRoutes: {
      '/api/latest': async (route) => {
        await route.fulfill({ json: latestPayload });
      },
    },
    onWebSocket: (ws) => {
      if (new URL(ws.url()).pathname === '/ws/canvas-state') {
        stateSocket = ws;
        ws.send(JSON.stringify({ type: 'state_ready' }));
      }
    },
  });

  await expect.poll(() => stateSocket !== null).toBe(true);
  // Wait for initial page-load layout transitions (e.g. sidebar) to settle before measuring reveal stability.
  await page.evaluate(async () => {
    await document.fonts.ready;
    const transitions = document
      .getAnimations()
      .filter((anim) => anim instanceof CSSTransition);
    await Promise.all(transitions.map((anim) => anim.finished.catch(() => {})));
  });

  interface RectSnapshot {
    readonly left: number;
    readonly top: number;
    readonly width: number;
    readonly height: number;
  }

  interface RevealGeometrySnapshot {
    readonly overlay: RectSnapshot;
    readonly narration: RectSnapshot;
    readonly bubble1: RectSnapshot;
    readonly bubble2: RectSnapshot;
    readonly speaker1: RectSnapshot;
    readonly speaker2: RectSnapshot;
    readonly firstWord: RectSnapshot;
    readonly midWord: RectSnapshot;
    readonly lastWord: RectSnapshot;
    readonly speaker1Visibility: string;
    readonly speaker2Visibility: string;
    readonly hiddenWordCount: number;
    readonly totalWordCount: number;
  }

  const readGeometry = (): Promise<RevealGeometrySnapshot> =>
    page.evaluate(() => {
      const toRect = (el: Element): RectSnapshot => {
        const rect = el.getBoundingClientRect();
        return {
          left: rect.left,
          top: rect.top,
          width: rect.width,
          height: rect.height,
        };
      };
      const overlay = document.getElementById('scene-dialogue-overlay')!;
      const narration = overlay.querySelector('.scene-description')!;
      const bubbles = overlay.querySelectorAll('.scene-dialogue-bubble');
      const bubble1 = bubbles[0];
      const bubble2 = bubbles[1];
      const speaker1 = bubble1.querySelector('.scene-dialogue-speaker')!;
      const speaker2 = bubble2.querySelector('.scene-dialogue-speaker')!;
      const bubble1Words = bubble1.querySelectorAll('.scene-reveal-word');
      const allRevealTargets = overlay.querySelectorAll('.scene-reveal-word, .text-span .word, .text-span .char');
      const hiddenWords = overlay.querySelectorAll('.scene-dialogue-text .scene-reveal-hidden');

      return {
        overlay: toRect(overlay),
        narration: toRect(narration),
        bubble1: toRect(bubble1),
        bubble2: toRect(bubble2),
        speaker1: toRect(speaker1),
        speaker2: toRect(speaker2),
        firstWord: toRect(bubble1Words[0]),
        midWord: toRect(bubble1Words[Math.floor(bubble1Words.length / 2)]),
        lastWord: toRect(bubble1Words[bubble1Words.length - 1]),
        speaker1Visibility: getComputedStyle(speaker1).visibility,
        speaker2Visibility: getComputedStyle(speaker2).visibility,
        hiddenWordCount: hiddenWords.length,
        totalWordCount: allRevealTargets.length,
      };
    });

  // Trigger a scene with narration + a long wrapping dialogue line + a second dialogue line with an effect.
  latestPayload = {
    ...latestPayload,
    time: 2,
    narration: 'Rain lashes the cobblestones as the harbor watch gathers beneath the iron arch.',
    scene_dialogue: [
      { speaker: 'Captain', text: longSentence, kind: 'speech' },
      {
        speaker: 'Lookout',
        text: secondLine,
        kind: 'speech',
        spans: [{ text: secondLine, effect: 'glow' }],
      },
    ],
    committed_scene_speech_generation: 2,
  };
  stateSocket!.send(JSON.stringify({ type: 'state_changed', domains: ['latest'] }));

  // Wait for both bubbles to be pre-mounted immediately when the scene updates.
  await expect(page.locator('#scene-dialogue-overlay .scene-dialogue-bubble')).toHaveCount(2);

  const initial = await readGeometry();
  // Verify the long sentence actually wraps across multiple lines and reveal is still in progress.
  expect(initial.lastWord.top).toBeGreaterThan(initial.firstWord.top + 10);
  expect(initial.hiddenWordCount).toBeGreaterThan(0);
  expect(initial.speaker1Visibility).toBe('visible');
  expect(initial.speaker2Visibility).toBe('hidden');

  // Sample geometry partway through the reveal.
  await expect
    .poll(async () => (await readGeometry()).hiddenWordCount, { timeout: 6000 })
    .toBeLessThan(initial.hiddenWordCount);
  const midReveal = await readGeometry();

  // Wait until all words and the second speaker are revealed.
  await expect
    .poll(
      async () => {
        const snap = await readGeometry();
        return snap.hiddenWordCount === 0 && snap.speaker2Visibility === 'visible';
      },
      { timeout: 10000 },
    )
    .toBe(true);
  const finalSnap = await readGeometry();

  const expectSameRect = (label: string, actual: RectSnapshot, expected: RectSnapshot): void => {
    expect(Math.abs(actual.left - expected.left), `${label}.left: ${JSON.stringify({ actual, expected })}`).toBeLessThanOrEqual(0.5);
    expect(Math.abs(actual.top - expected.top), `${label}.top: ${JSON.stringify({ actual, expected })}`).toBeLessThanOrEqual(0.5);
    expect(Math.abs(actual.width - expected.width), `${label}.width: ${JSON.stringify({ actual, expected })}`).toBeLessThanOrEqual(0.5);
    expect(Math.abs(actual.height - expected.height), `${label}.height: ${JSON.stringify({ actual, expected })}`).toBeLessThanOrEqual(0.5);
  };

  for (const [phase, snapshot] of [['midReveal', midReveal], ['finalSnap', finalSnap]] as const) {
    expectSameRect(`${phase}.overlay`, snapshot.overlay, initial.overlay);
    expectSameRect(`${phase}.narration`, snapshot.narration, initial.narration);
    expectSameRect(`${phase}.bubble1`, snapshot.bubble1, initial.bubble1);
    expectSameRect(`${phase}.bubble2`, snapshot.bubble2, initial.bubble2);
    expectSameRect(`${phase}.speaker1`, snapshot.speaker1, initial.speaker1);
    expectSameRect(`${phase}.speaker2`, snapshot.speaker2, initial.speaker2);
    expectSameRect(`${phase}.firstWord`, snapshot.firstWord, initial.firstWord);
    expectSameRect(`${phase}.midWord`, snapshot.midWord, initial.midWord);
    expectSameRect(`${phase}.lastWord`, snapshot.lastWord, initial.lastWord);
  }
});

test('reduced motion reveals all scene dialogue immediately without hidden reveal spans', async ({
  canvas,
  page,
}) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await canvas.mount({
    html: '<div id="narration-pane"></div>',
  });

  const outcome = await page.evaluate(async (sceneUrl: string) => {
    const { createCanvasScene } = await window.__importModule<SceneModule>(sceneUrl);
    const overlay = document.getElementById('narration-pane') as HTMLElement;
    const scene = createCanvasScene({
      narrationPane: { element: overlay, prepare: () => {} },
    });

    scene.updateSceneDialogue(
      [
        { speaker: 'Captain', text: 'First line.', kind: 'speech' },
        { speaker: 'Lookout', text: 'Second line.', kind: 'thought' },
      ],
      'Calm harbor.',
      null,
      1,
    );

    return {
      bubbleCount: overlay.querySelectorAll('.scene-dialogue-bubble').length,
      hiddenCount: overlay.querySelectorAll('.scene-reveal-hidden').length,
      fullText: Array.from(overlay.querySelectorAll('.scene-dialogue-text')).map(
        (el) => el.textContent,
      ),
    };
  }, SCENE_MODULE_URL);

  expect(outcome.bubbleCount).toBe(2);
  expect(outcome.hiddenCount).toBe(0);
  expect(outcome.fullText).toEqual(['First line.', 'Second line.']);
});

test('styled narration spans flow inline without forcing block line breaks', async ({
  canvas,
  page,
}) => {
  const textEffectsCss = fs
    .readFileSync(path.join(REPO_ROOT, 'frontend/static/css/text-effects.css'), 'utf8')
    .replace(/@import\s+url\([^)]+\);/g, '');
  await canvas.mount({
    html: '<div id="narration-pane" style="width: 480px; font-size: 18px; line-height: 1.4;"></div>',
  });
  await page.addStyleTag({ content: textEffectsCss });

  const outcome = await page.evaluate(async (sceneUrl: string) => {
    const { createCanvasScene } = await window.__importModule<SceneModule>(sceneUrl);
    const overlay = document.getElementById('narration-pane') as HTMLElement;
    const scene = createCanvasScene({
      narrationPane: { element: overlay, prepare: () => {} },
    });

    const prefix = 'The Bakelite selector clicks onto Channel 2 as ';
    const highlighted =
      'the warming amber light of the annex radio relay hums to life against the alpine blizzard';
    const suffix = ' across the copper wire.';

    scene.updateSceneDialogue(
      [],
      `${prefix}${highlighted}${suffix}`,
      [
        { text: prefix, effect: 'none', font: 'default' },
        { text: highlighted, effect: 'glow', font: 'default' },
        { text: suffix, effect: 'none', font: 'default' },
      ],
      1,
    );

    const spans = Array.from(overlay.querySelectorAll<HTMLElement>('.scene-description .text-span'));
    const prefixRects = Array.from(spans[0].getClientRects());
    const styledRects = Array.from(spans[1].getClientRects());
    const lastPrefixLineTop = prefixRects[prefixRects.length - 1].top;
    const firstStyledLineTop = styledRects[0].top;

    return {
      styledDisplay: window.getComputedStyle(spans[1]).display,
      styledLineCount: styledRects.length,
      sameLineDelta: Math.abs(firstStyledLineTop - lastPrefixLineTop),
    };
  }, SCENE_MODULE_URL);

  expect(outcome.styledDisplay).toBe('inline');
  expect(outcome.styledLineCount).toBeGreaterThan(1);
  expect(outcome.sameLineDelta).toBeLessThanOrEqual(2);
});
