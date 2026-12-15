import type { WebSocketRoute } from '@playwright/test';
import { CANVAS_ORIGIN, expect, test } from '../testing/canvas_fixtures';

interface AudioClockWindow extends Window {
  effectStarts: { loop: boolean; duration: number; time: number }[];
  effectStops: number;
}

test('latest audio state reaches the real canvas Web Audio player and stops through state notifications', async ({ canvas, page }) => {
  await page.addInitScript(() => {
    const win = window as unknown as AudioClockWindow;
    win.effectStarts = [];
    win.effectStops = 0;
    const start = AudioBufferSourceNode.prototype.start;
    const stop = AudioScheduledSourceNode.prototype.stop;
    AudioBufferSourceNode.prototype.start = function(when?: number, offset?: number, duration?: number): void {
      win.effectStarts.push({ loop: this.loop, duration: this.buffer?.duration ?? 0, time: when ?? 0 });
      start.call(this, when ?? 0, offset ?? 0, duration);
    };
    AudioScheduledSourceNode.prototype.stop = function(when?: number): void {
      win.effectStops++;
      stop.call(this, when ?? 0);
    };
  });
  const header = Buffer.from('524946464403000057415645666d74201000000001000100401f0000401f0000010008006461746120030000', 'hex');
  await canvas.serveRoute(CANVAS_ORIGIN + '/effect.wav', route => route.fulfill({
    contentType: 'audio/wav', body: Buffer.concat([header, Buffer.alloc(800, 128)]),
  }));
  let revision = 1;
  let stateSocket: WebSocketRoute | undefined;
  await canvas.openCanvas({
    onWebSocket: socket => {
      if (socket.url().includes('/ws/canvas-state')) stateSocket = socket;
    },
    apiRoutes: {
      '/api/latest': route => route.fulfill({ json: {
        sound_effects: {
          epoch: 'session', revision, events: [],
          loop: revision === 1 ? { id: 'rain', url: '/effect.wav', created_at: Date.now() / 1000, expires_at: null, loop: true } : null,
        },
      } }),
    },
  });
  await page.locator('#music-status').click();
  await expect.poll(() => page.evaluate(() => (window as unknown as AudioClockWindow).effectStarts.length)).toBe(1);
  const started = await page.evaluate(() => (window as unknown as AudioClockWindow).effectStarts[0]);
  expect(started.loop).toBe(true);
  expect(started.duration).toBeCloseTo(0.1, 2);
  revision = 2;
  await expect.poll(() => Boolean(stateSocket)).toBe(true);
  stateSocket!.send(JSON.stringify({ type: 'state_changed', domains: ['latest'] }));
  await expect.poll(() => page.evaluate(() => (window as unknown as AudioClockWindow).effectStops)).toBe(1);
});
