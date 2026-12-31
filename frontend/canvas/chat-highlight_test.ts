import fs from 'node:fs';
import path from 'node:path';
import type { WebSocketRoute } from '@playwright/test';
import { expect, TEMPLATES_DIR, test } from '../testing/canvas_fixtures';

interface AgentThoughtState {
  text: string;
  highlighted: boolean;
}

const TEMPLATES = ['canvas', 'popout'] as const;

for (const templateName of TEMPLATES) {
  test(`${templateName} updates current-thought highlighting without changing message`, async ({
    canvas,
    page,
  }) => {
    let currentThought: AgentThoughtState = { text: 'Hello', highlighted: false };
    let stateSocket: WebSocketRoute | null = null;

    if (templateName === 'canvas') {
      await canvas.openCanvas({
        viewport: { width: 1400, height: 900 },
        apiRoutes: {
          '/api/latest': async (route) => {
            await route.fulfill({
              json: {
                viewer_collab_enabled: true,
                agent_thought: currentThought,
              },
            });
          },
        },
        onWebSocket: (ws) => {
          if (new URL(ws.url()).pathname === '/ws/canvas-state') {
            stateSocket = ws;
            ws.send(JSON.stringify({ type: 'state_ready' }));
          }
        },
      });
    } else {
      const popoutHtml = await fs.promises.readFile(path.join(TEMPLATES_DIR, 'popout.html'), 'utf-8');
      await canvas.serveRoute(
        (url) => url.origin === canvas.origin && url.pathname === '/popout',
        async (route) => {
          await route.fulfill({ body: popoutHtml, contentType: 'text/html; charset=utf-8' });
        },
      );
      await canvas.serveRoute('https://fonts.googleapis.com/**', async (route) => {
        await route.fulfill({ status: 200, contentType: 'text/css; charset=utf-8', body: '' });
      });
      await canvas.serveRoute(`${canvas.origin}/favicon.png`, async (route) => {
        await route.fulfill({ status: 204 });
      });
      await canvas.serveRoute(
        (url) => url.origin === canvas.origin && url.pathname === '/api/auth/me',
        async (route) => {
          await route.fulfill({ json: { authenticated: false } });
        },
      );
      await canvas.serveRoute(
        (url) => url.origin === canvas.origin && url.pathname === '/api/chat',
        async (route) => {
          await route.fulfill({ json: [] });
        },
      );
      await canvas.serveRoute(
        (url) => url.origin === canvas.origin && url.pathname === '/api/latest',
        async (route) => {
          await route.fulfill({ json: { agent_thought: currentThought } });
        },
      );
      await page.routeWebSocket(/wss?:\/\/canvas\.test\/ws\/.*/, (ws) => {
        if (new URL(ws.url()).pathname === '/ws/canvas-state') {
          stateSocket = ws;
          ws.send(JSON.stringify({ type: 'state_ready' }));
        }
      });
      await page.goto(`${canvas.origin}/popout?theater_id=stage`);
    }

    await expect.poll(() => stateSocket !== null).toBe(true);

    const card = page.locator('.agent-thought-card');
    const thoughtText = page.locator('#agent-thought-text');

    await expect(thoughtText).toHaveText('Hello');
    await expect(card).toHaveClass('agent-thought-card');
    const normalShadow = await card.evaluate((el) => getComputedStyle(el).boxShadow);

    currentThought = { text: 'Hello', highlighted: true };
    stateSocket!.send(JSON.stringify({ type: 'state_changed', domains: ['latest'] }));
    await expect(card).toHaveClass('agent-thought-card is-highlighted');
    const highlightedShadow = await card.evaluate((el) => getComputedStyle(el).boxShadow);
    expect(highlightedShadow).not.toBe(normalShadow);
    await expect(thoughtText).toHaveText('Hello');

    currentThought = { text: 'Hello', highlighted: false };
    stateSocket!.send(JSON.stringify({ type: 'state_changed', domains: ['latest'] }));
    await expect(card).toHaveClass('agent-thought-card');
    await expect(thoughtText).toHaveText('Hello');
  });
}

test('fullscreen mode glows collapsed chat panel opening tab when agent thought is highlighted', async ({
  canvas,
  page,
}) => {
  let currentThought: AgentThoughtState = { text: 'Hello', highlighted: false };
  let stateSocket: WebSocketRoute | null = null;

  await canvas.openCanvas({
    viewport: { width: 1400, height: 900 },
    apiRoutes: {
      '/api/latest': async (route) => {
        await route.fulfill({
          json: {
            viewer_collab_enabled: true,
            agent_thought: currentThought,
          },
        });
      },
    },
    onWebSocket: (ws) => {
      if (new URL(ws.url()).pathname === '/ws/canvas-state') {
        stateSocket = ws;
        ws.send(JSON.stringify({ type: 'state_ready' }));
      }
    },
  });

  await page.evaluate(() => {
    let fullscreenActive = false;
    Object.defineProperty(document, 'fullscreenElement', {
      configurable: true,
      get: () => (fullscreenActive ? document.documentElement : null),
    });
    document.documentElement.requestFullscreen = async () => {
      fullscreenActive = true;
      document.dispatchEvent(new Event('fullscreenchange'));
    };
    document.exitFullscreen = async () => {
      fullscreenActive = false;
      document.dispatchEvent(new Event('fullscreenchange'));
    };
  });

  await expect.poll(() => stateSocket !== null).toBe(true);

  const sidebar = page.locator('#chat-sidebar');
  const sideToggle = page.locator('#chat-side-toggle-btn');
  const fullscreenBtn = page.locator('#fullscreen-btn');

  const normalTabShadow = await sideToggle.evaluate((el) => getComputedStyle(el).boxShadow);

  // Enter fullscreen: sidebar collapses and tab does not glow while thought is unhighlighted.
  await fullscreenBtn.click();
  await expect(page.locator('body')).toHaveClass(/fullscreen-cinematic/);
  await expect(sidebar).toHaveClass(/collapsed/);
  await expect(sideToggle).not.toHaveClass(/is-highlighted/);
  expect(await sideToggle.evaluate((el) => getComputedStyle(el).boxShadow)).toBe(normalTabShadow);

  // Highlighting the thought glows the collapsed chat panel opening tab in fullscreen.
  currentThought = { text: 'Hello', highlighted: true };
  stateSocket!.send(JSON.stringify({ type: 'state_changed', domains: ['latest'] }));
  await expect(sideToggle).toHaveClass(/is-highlighted/);
  const glowingTabShadow = await sideToggle.evaluate((el) => getComputedStyle(el).boxShadow);
  expect(glowingTabShadow).not.toBe(normalTabShadow);
  const animationName = await sideToggle.evaluate((el) => getComputedStyle(el).animationName);
  expect(animationName).toBe('chat-side-toggle-thought-glow');

  // Opening the chat panel in fullscreen stops the tab glow while the thought card itself is visible.
  await sideToggle.click();
  await expect(sidebar).not.toHaveClass(/collapsed/);
  expect(await sideToggle.evaluate((el) => getComputedStyle(el).boxShadow)).toBe(normalTabShadow);

  // Collapsing the panel again restores the tab glow.
  await sideToggle.click();
  await expect(sidebar).toHaveClass(/collapsed/);
  expect(await sideToggle.evaluate((el) => getComputedStyle(el).animationName)).toBe(
    'chat-side-toggle-thought-glow',
  );

  // Clearing the thought highlight removes the tab glow.
  currentThought = { text: 'Hello', highlighted: false };
  stateSocket!.send(JSON.stringify({ type: 'state_changed', domains: ['latest'] }));
  await expect(sideToggle).not.toHaveClass(/is-highlighted/);
  expect(await sideToggle.evaluate((el) => getComputedStyle(el).boxShadow)).toBe(normalTabShadow);
});
