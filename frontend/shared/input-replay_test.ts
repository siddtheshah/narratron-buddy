import { expect, test, type CanvasHarness } from '../testing/canvas_fixtures';
import type { Page } from '@playwright/test';

type InputReplayModule = typeof import('./input-replay.js');

interface SentFrame {
  readonly kind: 'text' | 'binary';
  readonly text?: string;
  readonly bytes?: number[];
}

interface ReplayTestHarness {
  readonly sent: SentFrame[];
  readonly replayed: Array<{ kind: string; attempt: number }>;
  setSocketOpen(open: boolean): void;
  setCanReplay(allowed: boolean): void;
  advanceMs(ms: number): void;
  fireTimers(): void;
  beginVoiceClip(): void;
  appendVoiceBytes(bytes: number[]): void;
  endVoiceClip(allowReplay?: boolean): void;
  recordTextInput(text: string): void;
  markInputQueued(): void;
  getScheduledDelays(): number[];
  observeState(
    snapshot: {
      imageKey?: string;
      agentThoughtText?: string;
      agentThoughtTime?: number;
      musicKey?: string;
    },
    hasActiveTool?: boolean,
  ): void;
  onSocketReady(): void;
  clear(): void;
  destroy(): void;
  hasBufferedInput(): boolean;
  getReplayAttempts(): number;
}

declare global {
  interface Window {
    replayHarness: ReplayTestHarness;
  }
}

async function mountReplay(
  canvas: CanvasHarness,
  page: Page,
  options: { timeoutMs?: number; queuedGraceMs?: number; minVoiceBytes?: number; maxVoiceBytes?: number } = {},
): Promise<void> {
  await canvas.mount();
  await page.evaluate(async ({ timeoutMs, queuedGraceMs, minVoiceBytes = 4, maxVoiceBytes = 1024 }) => {
    const mod = await window.__importModule<InputReplayModule>(
      '/static/generated/shared/input-replay.js',
    );
    const sent: SentFrame[] = [];
    const replayed: Array<{ kind: string; attempt: number }> = [];
    const scheduledDelays: number[] = [];
    let socketOpen = true;
    let canReplayAllowed = true;
    let nowMs = 1_000;
    let nextTimerId = 0;
    const timers = new Map<number, { fn: () => void; fireAt: number }>();

    const socket = {
      get readyState(): number {
        return socketOpen ? 1 : 3;
      },
      send(data: string | ArrayBuffer): void {
        if (typeof data === 'string') {
          sent.push({ kind: 'text', text: data });
        } else {
          sent.push({ kind: 'binary', bytes: Array.from(new Uint8Array(data)) });
        }
      },
    };

    const controller = mod.createInputReplayController({
      getSocket: () => socket,
      canReplay: () => canReplayAllowed,
      ...(timeoutMs !== undefined ? { noChangeTimeoutMs: timeoutMs } : {}),
      ...(queuedGraceMs !== undefined ? { queuedGraceMs } : {}),
      minVoiceBytes,
      maxVoiceBytes,
      onReplay: (input, attempt) => {
        replayed.push({ kind: input.kind, attempt });
      },
      setTimeoutFn: (fn, delay) => {
        const id = ++nextTimerId;
        scheduledDelays.push(delay);
        timers.set(id, { fn, fireAt: nowMs + delay });
        return id;
      },
      clearTimeoutFn: (id) => {
        timers.delete(id);
      },
    });

    window.replayHarness = {
      sent,
      replayed,
      setSocketOpen(open: boolean): void {
        socketOpen = open;
      },
      setCanReplay(allowed: boolean): void {
        canReplayAllowed = allowed;
      },
      advanceMs(ms: number): void {
        nowMs += ms;
        const due = Array.from(timers.entries()).filter(([, entry]) => entry.fireAt <= nowMs);
        for (const [id, entry] of due) {
          timers.delete(id);
          entry.fn();
        }
      },
      fireTimers(): void {
        const pending = Array.from(timers.entries());
        timers.clear();
        for (const [, entry] of pending) {
          entry.fn();
        }
      },
      beginVoiceClip(): void {
        controller.beginVoiceClip();
      },
      appendVoiceBytes(bytes: number[]): void {
        controller.appendVoiceChunk(new Uint8Array(bytes).buffer);
      },
      endVoiceClip(allowReplay = true): void {
        controller.endVoiceClip(allowReplay);
      },
      recordTextInput(text: string): void {
        controller.recordTextInput(text);
      },
      markInputQueued(): void {
        controller.markInputQueued();
      },
      getScheduledDelays(): number[] {
        return [...scheduledDelays];
      },
      observeState(snapshot, hasActiveTool = false): void {
        controller.observeVisibleState(mod.buildVisibleStateSignature(snapshot), hasActiveTool);
      },
      onSocketReady(): void {
        controller.onSocketReady();
      },
      clear(): void {
        controller.clear();
      },
      destroy(): void {
        controller.destroy();
      },
      hasBufferedInput(): boolean {
        return controller.hasBufferedInput();
      },
      getReplayAttempts(): number {
        return controller.getReplayAttempts();
      },
    };
  }, options);
}

test('replays buffered voice clip once when no visible change occurs', async ({ canvas, page }) => {
  await mountReplay(canvas, page);
  const result = await page.evaluate(() => {
    const h = window.replayHarness;
    h.observeState({ imageKey: 'img-1', agentThoughtText: 'Ready' });
    h.beginVoiceClip();
    h.appendVoiceBytes([1, 2, 3, 4]);
    h.appendVoiceBytes([5, 6, 7, 8]);
    h.endVoiceClip(true);

    // Same state arrives before timeout -> still no visible change.
    h.observeState({ imageKey: 'img-1', agentThoughtText: 'Ready' });
    h.fireTimers();
    // Firing again does not replay a second time.
    h.fireTimers();
    return {
      sent: h.sent,
      replayed: h.replayed,
      attempts: h.getReplayAttempts(),
    };
  });

  expect(result.attempts).toBe(1);
  expect(result.replayed).toEqual([{ kind: 'voice', attempt: 1 }]);
  expect(result.sent.length).toBe(4);
  expect(JSON.parse(result.sent[0].text ?? '{}').type).toBe('activity_start');
  expect(JSON.parse(result.sent[0].text ?? '{}').reason).toBe('auto_replay');
  expect(result.sent[1]).toEqual({ kind: 'binary', bytes: [1, 2, 3, 4] });
  expect(result.sent[2]).toEqual({ kind: 'binary', bytes: [5, 6, 7, 8] });
  expect(JSON.parse(result.sent[3].text ?? '{}').type).toBe('activity_end');
});

test('replays buffered text input once when no visible change occurs', async ({ canvas, page }) => {
  await mountReplay(canvas, page);
  const result = await page.evaluate(() => {
    const h = window.replayHarness;
    h.observeState({ imageKey: 'img-1' });
    h.recordTextInput('Open the tavern door');
    h.fireTimers();
    h.fireTimers();
    return { sent: h.sent, replayed: h.replayed };
  });

  expect(result.replayed).toEqual([{ kind: 'text', attempt: 1 }]);
  expect(result.sent).toEqual([
    { kind: 'text', text: JSON.stringify({ type: 'text', text: 'Open the tavern door' }) },
  ]);
});

test('cancels replay when visible state changes or a tool becomes active', async ({ canvas, page }) => {
  await mountReplay(canvas, page);
  const result = await page.evaluate(() => {
    const h = window.replayHarness;
    h.observeState({ imageKey: 'img-1' });
    h.recordTextInput('Draw a forest');
    // Visible image change cancels replay.
    h.observeState({ imageKey: 'img-2' });
    h.fireTimers();

    // Active tool indicator also cancels replay even before image changes.
    h.recordTextInput('Start battle music');
    h.observeState({ imageKey: 'img-2' }, true);
    h.fireTimers();
    return { sent: h.sent, replayed: h.replayed };
  });

  expect(result.sent).toEqual([]);
  expect(result.replayed).toEqual([]);
});

test('does not treat wandering error thought as a visible change', async ({ canvas, page }) => {
  await mountReplay(canvas, page);
  const result = await page.evaluate(() => {
    const h = window.replayHarness;
    h.observeState({ imageKey: 'img-1', agentThoughtText: '' });
    h.recordTextInput('Inspect the chest');
    h.observeState({ imageKey: 'img-1', agentThoughtText: 'wandering', agentThoughtTime: 99 });
    h.fireTimers();
    return { replayed: h.replayed };
  });

  expect(result.replayed).toEqual([{ kind: 'text', attempt: 1 }]);
});

test('waits for socket ready if disconnected when timeout fires and keeps only latest input', async ({
  canvas,
  page,
}) => {
  await mountReplay(canvas, page);
  const result = await page.evaluate(() => {
    const h = window.replayHarness;
    h.observeState({ imageKey: 'img-1' });
    h.recordTextInput('First input');
    h.recordTextInput('Second input');
    h.setSocketOpen(false);
    h.fireTimers();
    const sentWhileClosed = h.sent.length;
    h.setSocketOpen(true);
    h.onSocketReady();
    return { sentWhileClosed, sent: h.sent };
  });

  expect(result.sentWhileClosed).toBe(0);
  expect(result.sent).toEqual([
    { kind: 'text', text: JSON.stringify({ type: 'text', text: 'Second input' }) },
  ]);
});

test('ignores short or disallowed clips and respects clear', async ({ canvas, page }) => {
  await mountReplay(canvas, page, { minVoiceBytes: 8 });
  const result = await page.evaluate(() => {
    const h = window.replayHarness;
    h.beginVoiceClip();
    h.appendVoiceBytes([1, 2, 3]);
    h.endVoiceClip(true);
    h.fireTimers();

    h.beginVoiceClip();
    h.appendVoiceBytes([1, 2, 3, 4, 5, 6, 7, 8]);
    h.endVoiceClip(false);
    h.fireTimers();

    h.recordTextInput('Should be cleared');
    h.clear();
    h.fireTimers();
    return { sent: h.sent, hasBuffered: h.hasBufferedInput() };
  });

  expect(result.sent).toEqual([]);
  expect(result.hasBuffered).toBe(false);
});

test('uses 15s initial grace and refreshes to 15s when input is queued', async ({ canvas, page }) => {
  await mountReplay(canvas, page);
  const result = await page.evaluate(() => {
    const h = window.replayHarness;
    h.observeState({ imageKey: 'img-1' });
    h.recordTextInput('Wait for queue ack');
    h.advanceMs(2_000);
    // Backend confirms input reached the live agent queue: refreshes grace to 15s from now (t = 17s).
    h.markInputQueued();
    // Duplicate ack does not refresh again.
    h.markInputQueued();

    h.advanceMs(13_000); // t = 15s
    const sentAt15s = h.sent.length;
    h.advanceMs(1_999); // t = 16.999s
    const sentJustBefore17s = h.sent.length;
    h.advanceMs(1); // t = 17s
    const sentAt17s = h.sent.length;
    return {
      delays: h.getScheduledDelays(),
      sentAt15s,
      sentJustBefore17s,
      sentAt17s,
    };
  });

  expect(result.delays).toEqual([15_000, 15_000]);
  expect(result.sentAt15s).toBe(0);
  expect(result.sentJustBefore17s).toBe(0);
  expect(result.sentAt17s).toBe(1);
});
