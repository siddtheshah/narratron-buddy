import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { CANVAS_ORIGIN, REPO_ROOT, expect, test } from '../../../frontend/testing/canvas_fixtures';

test('sound effects bench handles an empty registry and plays a loop after polling', async ({ canvas, page }) => {
  const html = await readFile(path.join(REPO_ROOT, 'testlab/frontend/templates/sound_effects_benchmark.html'), 'utf8');
  let configured = false;
  let polls = 0;
  const prompt = { id: 'rain', title: 'Rain', duration_seconds: 8, loop: true, prompt: 'Steady rain' };
  await canvas.serveRoute(CANVAS_ORIGIN + '/sound-effects-benchmark', async route => {
    await route.fulfill({ contentType: 'text/html', body: html });
  });
  await canvas.serveRoute(CANVAS_ORIGIN + '/api/sound-effects-benchmark/**', async route => {
    const req = route.request();
    if (req.url().endsWith('/catalog')) {
      await route.fulfill({ json: { prompts: [prompt], providers: configured ? [
        { id: 'demo', name: 'Sonilo v1.1 (FAL)', default_selected: true },
        { id: 'eleven', name: 'ElevenLabs Sound Effects v3 (FAL)', description: 'Native seamless looping; 0.5–30 seconds.' },
        { id: 'stable', name: 'Stable Audio 3 Small SFX (FAL)', description: 'Looping guided by prompt; seamlessness is not guaranteed.' },
        { id: 'mmaudio', name: 'MMAudio v2 (FAL)', status: 'unconfigured', default_selected: true },
      ] : [] } });
    } else if (req.method() === 'POST') {
      expect(req.postDataJSON()).toMatchObject({ provider_ids: ['demo'], prompt_ids: ['rain'] });
      await route.fulfill({ json: { run_id: 'one' } });
    } else {
      const item = { prompt, provider_id: 'demo', repetition: 1, latency_ms: 123, audio_url: '/clip.wav' };
      await route.fulfill({ json: { items: [item], total: 1, status: ++polls === 1 ? 'running' : 'completed' } });
    }
  });
  await canvas.serveRoute(CANVAS_ORIGIN + '/clip.wav', async route => {
    // 100 ms of mono 8-bit PCM silence at 8 kHz.
    const header = Buffer.from('524946464403000057415645666d74201000000001000100401f0000401f0000010008006461746120030000', 'hex');
    await route.fulfill({ contentType: 'audio/wav', body: Buffer.concat([header, Buffer.alloc(800, 128)]) });
  });
  await page.goto(CANVAS_ORIGIN + '/sound-effects-benchmark');
  await expect(page.getByText(/No provider available/)).toBeVisible();
  await expect(page.getByRole('button')).toBeDisabled();
  configured = true;
  await page.reload();
  await expect(page.getByText('Native seamless looping; 0.5–30 seconds.')).toBeVisible();
  await expect(page.getByText('Looping guided by prompt; seamlessness is not guaranteed.')).toBeVisible();
  await expect(page.getByLabel(/MMAudio/)).toBeDisabled();
  await expect(page.getByLabel(/MMAudio/)).not.toBeChecked();
  await expect(page.getByLabel(/Sonilo/)).toBeChecked();
  await expect(page.getByLabel(/ElevenLabs/)).not.toBeChecked();
  await page.getByLabel(/Rain/).check();
  await page.getByRole('button').click();
  await expect(page.getByRole('status')).toContainText('completed');
  await expect(page.locator('article')).toContainText('123 ms');
  const audio = page.locator('audio');
  await expect(audio).toHaveJSProperty('loop', true);
  await audio.evaluate(async (element: HTMLAudioElement) => {
    await element.play();
    element.pause();
  });
});
