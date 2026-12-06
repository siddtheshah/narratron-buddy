import fs from 'node:fs';
import path from 'node:path';
import type { WebSocketRoute } from '@playwright/test';
import { expect, REPO_ROOT, test } from '../testing/canvas_fixtures';
import {
  loadGameSnapshots,
  parseSubmittedAction,
  type SubmittedGameAction,
} from '../testing/game_fixtures';
import type { GamePayload } from '../game/game-renderer.js';
import type { HistoryItem } from './history-paging.js';

const snapshots = loadGameSnapshots();

test('opening a game creates a bookmarkable page with independent annotations', async ({
  canvas,
  page,
}) => {
  const game: GamePayload = {
    definition_hash: 'relay',
    revision: 0,
    rendered_canvas: {
      kind: 'svg',
      props: { viewBox: '0 0 100 50' },
      children: [{ kind: 'circle', props: { cx: 50, cy: 25, r: 10 }, children: [], action: null }],
      action: null,
    },
  };
  const imagePage: HistoryItem = {
    kind: 'image', page_id: 'image-page', url: '/static/narratron-avatar.png', time: 1,
  };
  const gamePage: HistoryItem = {
    kind: 'game', page_id: 'game-page', game_definition_hash: 'relay', game_view_box: '0 0 100 50',
    canvas_page: { width: 100, height: 50 },
  };
  const history = [imagePage];
  let cursor = 0;
  const actions: { action: string; page_id?: string }[] = [];
  const doodleSnapshot = (pageId: string | null) => ({
    type: 'doodle_snapshot',
    page_id: pageId,
    enabled: true,
    batches: [],
    stamps: [],
    annotations: pageId === 'game-page'
      ? [{ type: 'text', id: 'note', x: 0.5, y: 0.5, size: 25, text: 'Game clue' }]
      : [],
  });

  await canvas.openCanvas({
    isOrator: true,
    apiRoutes: {
      '/api/latest': async (route) => {
        // The last published page stays the same when the client leaves and reopens the bookmark between polls.
        const publishedCursor = history.length - 1;
        await route.fulfill({
          json: { history, orator_cursor: publishedCursor, latest: history[publishedCursor]?.url ?? null, game_state: game },
        });
      },
      '/api/doodles': async (route, url) =>
        route.fulfill({ json: doodleSnapshot(url.searchParams.get('page_id')) }),
      '/api/theaters/stage/orator-action': async (route) => {
        const body = route.request().postDataJSON() as { action: string; page_id?: string };
        actions.push(body);
        if (body.action === 'show_game_page') {
          history.push(gamePage);
          cursor = 1;
        } else if (body.action === 'previous_image') {
          cursor = 0;
        } else if (body.action === 'bookmark_page' && body.page_id === gamePage.page_id) {
          cursor = 1;
        }
        await route.fulfill({ json: { orator_cursor: cursor } });
      },
    },
    onWebSocket(ws) {
      const url = new URL(ws.url());
      if (url.pathname !== '/ws/doodle') return;
      ws.send(JSON.stringify(doodleSnapshot(url.searchParams.get('page_id') ?? history[cursor]?.page_id ?? null)));
      ws.onMessage((message) => {
        const request = JSON.parse(String(message)) as { type?: string; page_id?: string };
        if (request.type === 'subscribe_doodles') {
          ws.send(JSON.stringify(doodleSnapshot(request.page_id ?? null)));
        }
      });
    },
  });

  const scene = page.locator('#game-canvas-scene');
  const clue = page.locator('#canvas-text-layer').getByText('Game clue');
  const toggle = page.getByRole('button', { name: 'Toggle game canvas' });
  await expect(scene).toBeHidden();
  await expect(toggle).toBeVisible();
  await toggle.click();
  await expect(scene.locator('circle')).toBeVisible();
  await expect(clue).toBeVisible();
  await expect(toggle).toBeVisible();
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  await expect(page.locator('#page-indicator')).toHaveText('2 / 2');

  const bookmark = page.getByRole('button', { name: 'Bookmark current page' });
  await bookmark.click();
  await page.locator('#page-prev-btn').click();
  await expect(scene).toBeHidden();
  await expect(clue).toHaveCount(0);
  await expect(toggle).toBeVisible();
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await expect(page.locator('#page-indicator')).toHaveText('1 / 2');

  await bookmark.hover();
  await page.locator('.bookmark-item').filter({ hasText: 'Game canvas' }).click();
  await expect(scene.locator('circle')).toBeVisible();
  await expect(clue).toBeVisible();
  await expect(toggle).toBeVisible();
  expect(actions).toEqual([
    { action: 'show_game_page' },
    { action: 'previous_image' },
    { action: 'bookmark_page', page_id: 'game-page' },
  ]);
});

test('game toggle button stays visible and clickable inside and outside a game page', async ({
  canvas,
  page,
}) => {
  const game: GamePayload = {
    definition_hash: 'relay',
    revision: 0,
    rendered_canvas: {
      kind: 'svg',
      props: { viewBox: '0 0 100 50' },
      children: [{ kind: 'circle', props: { cx: 50, cy: 25, r: 10 }, children: [], action: null }],
      action: null,
    },
  };
  const imagePage: HistoryItem = {
    kind: 'image', page_id: 'image-page', url: '/static/narratron-avatar.png', time: 1,
  };
  const gamePage: HistoryItem = {
    kind: 'game', page_id: 'game-page', game_definition_hash: 'relay', game_view_box: '0 0 100 50',
    canvas_page: { width: 100, height: 50 },
  };
  const history = [imagePage];
  let cursor = 0;
  const actions: { action: string; page_id?: string }[] = [];

  await canvas.openCanvas({
    isOrator: true,
    apiRoutes: {
      '/api/latest': async (route) => {
        await route.fulfill({
          json: {
            history,
            orator_cursor: cursor,
            latest: history[cursor]?.url ?? null,
            game_state: game,
          },
        });
      },
      '/api/doodles': async (route, url) =>
        route.fulfill({
          json: {
            type: 'doodle_snapshot',
            page_id: url.searchParams.get('page_id'),
            enabled: true,
            batches: [],
            stamps: [],
            annotations: [],
          },
        }),
      '/api/theaters/stage/orator-action': async (route) => {
        const body = route.request().postDataJSON() as { action: string; page_id?: string };
        actions.push(body);
        if (body.action === 'show_game_page') {
          if (!history.some((item) => item.page_id === gamePage.page_id)) {
            history.push(gamePage);
          }
          cursor = history.findIndex((item) => item.page_id === gamePage.page_id);
        } else if (body.action === 'bookmark_page' && body.page_id) {
          cursor = history.findIndex((item) => item.page_id === body.page_id);
        }
        await route.fulfill({ json: { orator_cursor: cursor } });
      },
    },
  });

  const scene = page.locator('#game-canvas-scene');
  const toggle = page.getByRole('button', { name: 'Toggle game canvas' });

  await expect(scene).toBeHidden();
  await expect(toggle).toBeVisible();
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');

  // Outside game page -> click opens game page
  await toggle.click();
  await expect(scene.locator('circle')).toBeVisible();
  await expect(page.locator('#page-indicator')).toHaveText('2 / 2');
  await expect(toggle).toBeVisible();
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');

  // Inside game page -> click returns to the previous scene page
  await toggle.click();
  await expect(scene).toBeHidden();
  await expect(page.locator('#page-indicator')).toHaveText('1 / 2');
  await expect(toggle).toBeVisible();
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');

  // Clicking again reopens the existing game page
  await toggle.click();
  await expect(scene.locator('circle')).toBeVisible();
  await expect(page.locator('#page-indicator')).toHaveText('2 / 2');
  await expect(toggle).toBeVisible();
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');

  expect(actions).toEqual([
    { action: 'show_game_page' },
    { action: 'bookmark_page', page_id: 'image-page' },
    { action: 'show_game_page' },
  ]);
});

test('viewer can toggle game canvas both outside and inside a game page', async ({
  canvas,
  page,
}) => {
  const game: GamePayload = {
    definition_hash: 'relay',
    revision: 0,
    rendered_canvas: {
      kind: 'svg',
      props: { viewBox: '0 0 100 50' },
      children: [{ kind: 'circle', props: { cx: 50, cy: 25, r: 10 }, children: [], action: null }],
      action: null,
    },
  };
  const imagePage: HistoryItem = {
    kind: 'image', page_id: 'image-page', url: '/static/narratron-avatar.png', time: 1,
  };
  const gamePage: HistoryItem = {
    kind: 'game', page_id: 'game-page', game_definition_hash: 'relay', game_view_box: '0 0 100 50',
    canvas_page: { width: 100, height: 50 },
  };
  const history = [imagePage, gamePage];
  let cursor = 0;

  await canvas.openCanvas({
    isOrator: false,
    apiRoutes: {
      '/api/latest': async (route) => {
        await route.fulfill({
          json: {
            history,
            orator_cursor: cursor,
            latest: history[cursor]?.url ?? null,
            game_state: game,
          },
        });
      },
      '/api/doodles': async (route, url) =>
        route.fulfill({
          json: {
            type: 'doodle_snapshot',
            page_id: url.searchParams.get('page_id'),
            enabled: true,
            batches: [],
            stamps: [],
            annotations: [],
          },
        }),
    },
  });

  const scene = page.locator('#game-canvas-scene');
  const toggle = page.getByRole('button', { name: 'Toggle game canvas' });

  // Outside game page (page 1 / 2)
  await expect(scene).toBeHidden();
  await expect(toggle).toBeVisible();
  await toggle.click();
  await expect(scene.locator('circle')).toBeVisible();
  await toggle.click();
  await expect(scene).toBeHidden();

  // Navigate to game page (page 2 / 2)
  await page.locator('#page-next-btn').click();
  await expect(scene.locator('circle')).toBeVisible();
  await expect(toggle).toBeVisible();
  await toggle.click();
  await expect(scene).toBeHidden();
  await toggle.click();
  await expect(scene.locator('circle')).toBeVisible();
});

test('the game button opens and closes the committed canvas for a viewer', async ({
  canvas,
  page,
}) => {
  let socket: WebSocketRoute | undefined;
  const sceneAt = (revision: number): GamePayload => ({
    definition_hash: 'beacon-relay',
    revision,
    rendered_canvas: {
      kind: 'svg',
      props: { viewBox: '0 0 100 100' },
      children: [{ kind: 'circle', props: { cx: 30 + 25 * revision, cy: 50, r: 10 }, children: [], action: null }],
      action: null,
    },
  });
  let game: GamePayload | null = sceneAt(0);
  await canvas.openCanvas({
    isOrator: false,
    apiRoutes: {
      '/api/latest': async (route) => route.fulfill({ json: { game_state: game } }),
    },
    onWebSocket: (ws) => {
      if (new URL(ws.url()).pathname !== '/ws/canvas-state') return;
      socket = ws;
      ws.send(JSON.stringify({ type: 'state_ready' }));
    },
  });

  const scene = page.locator('#game-canvas-scene');
  const piece = scene.locator('circle');
  const toggle = page.getByRole('button', { name: 'Toggle game canvas' });
  await expect(scene).toBeHidden();
  await toggle.click();
  await expect(piece).toBeVisible();
  await expect(piece).toHaveAttribute('cx', '30');
  await expect(page.locator('#game-state-layer')).toBeHidden();
  expect(socket).toBeDefined();
  const update = JSON.stringify({ type: 'state_changed', domains: ['latest'] });

  game = sceneAt(1);
  socket!.send(update);
  await expect(piece).toHaveAttribute('cx', '55');
  await expect(page.locator('#game-state-layer')).toBeHidden();

  await toggle.click();
  await expect(scene).toBeHidden();
  await toggle.click();
  await expect(piece).toHaveAttribute('cx', '55');

  game = null;
  socket!.send(update);
  await expect(scene).toBeHidden();
  await expect(piece).toHaveCount(0);
});

test('winning checkers refreshes the page and keeps crown when panel closes', async ({
  canvas,
  page,
}) => {
  canvas.allowPageErrors();
  const crownPath = path.join(REPO_ROOT, 'adventures', 'example_adventure', 'stamps', 'crown.png');
  const crownBytes = fs.readFileSync(crownPath);
  const stampUrl = snapshots.checkers_near_win_stamps.stamps[0].url;
  expect(stampUrl.startsWith('/theaters/checkers/output/')).toBe(true);

  const submitted: SubmittedGameAction[] = [];
  let currentGame: GamePayload = snapshots.checkers_near_win_0;
  let hasWon = false;

  const canvasTs = fs.readFileSync(
    path.join(REPO_ROOT, 'frontend', 'canvas', 'canvas.ts'),
    'utf-8',
  );
  expect(canvasTs).toContain('const gameCanvasRevision = data.game_state?.canvas_revision;');
  expect(canvasTs).toContain('void requestPageDoodles();');

  await canvas.serveRoute(
    (url) =>
      url.origin === canvas.origin &&
      (url.pathname === '/latest' ||
        url.pathname === '/doodles' ||
        url.pathname === '/action' ||
        url.pathname === stampUrl),
    async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname === '/latest') {
        await route.fulfill({ json: { game_state: currentGame } });
        return;
      }
      if (url.pathname === '/doodles') {
        await route.fulfill({
          json: hasWon
            ? snapshots.checkers_near_win_stamps
            : { ...snapshots.checkers_near_win_stamps, stamps: [] },
        });
        return;
      }
      if (url.pathname === '/action') {
        const action = parseSubmittedAction(route.request().postData());
        expect(action.canvas_revision).not.toBeUndefined();
        expect(action.canvas_revision).not.toBeNull();
        submitted.push(action);
        if (action.name === 'select') {
          currentGame = snapshots.checkers_near_win_1;
        } else {
          currentGame = snapshots.checkers_near_win_2;
          hasWon = true;
        }
        await route.fulfill({ json: currentGame });
        return;
      }
      await route.fulfill({ body: crownBytes, contentType: 'image/png' });
    },
  );

  await canvas.mount({
    viewport: { width: 1100, height: 800 },
    stylesheets: ['/static/css/chat.css'],
    inlineStyles: ['body { margin: 0; background: #1c2634; color: white; }'],
    html: `
      <div id="image-container" style="position:relative;width:1000px;height:700px">
        <canvas id="drawing" width="1000" height="700"></canvas>
        <div id="canvas-stamp-layer" style="position:absolute;inset:0"></div>
        <button id="toggle">Game</button>
        <div id="game"></div>
      </div>
    `,
    moduleScripts: [
      `
      import { createGameRenderer } from '/static/generated/game/game-renderer.js';
      import { createDoodleRenderer } from '/static/generated/canvas/doodle-renderer.js';
      let lastGameCanvasRevision = null;
      const stamps = createDoodleRenderer({
        canvas: document.querySelector('#drawing'),
        stampLayer: document.querySelector('#canvas-stamp-layer'),
        canMoveStamp: () => true,
      });
      async function requestPageDoodles() {
        const snapshot = await (await fetch('/doodles')).json();
        stamps.redraw(snapshot.stamps);
      }
      async function refresh() {
        const data = await (await fetch('/latest')).json();
        gameRenderer.render(data.game_state);
        const gameCanvasRevision = data.game_state?.canvas_revision;
        if (gameCanvasRevision !== undefined && gameCanvasRevision !== lastGameCanvasRevision) {
          lastGameCanvasRevision = gameCanvasRevision;
          void requestPageDoodles();
        }
      }
      const gameRenderer = createGameRenderer({
        container: document.querySelector('#game'),
        toggleButton: document.querySelector('#toggle'),
        canEdit: () => true,
        actionUrl: () => '/action',
        refresh,
        initiallyOpen: true,
      });
      refresh();
      `,
    ],
  });

  const frame = page.frameLocator('iframe.game-html-panel');
  await frame.locator('#square-42').click();
  await frame.locator('#square-28').click();
  await expect(frame.locator('#status')).toHaveText('Red wins');

  const crown = page.locator('.canvas-stamp-annotation');
  await expect(crown).toHaveCount(1);
  await expect(crown.locator('img')).toBeVisible();
  const naturalWidth = await page.evaluate(
    () => (document.querySelector('.canvas-stamp-annotation img') as HTMLImageElement | null)?.naturalWidth ?? 0,
  );
  expect(naturalWidth).toBeGreaterThan(0);
  expect(hasWon).toBe(true);
  expect(submitted).toHaveLength(2);

  await page.locator('#toggle').click();
  await expect(page.locator('#game')).toBeHidden();
  await expect(crown).toBeVisible();

  await page.reload();
  await expect(crown).toHaveCount(1);
  await expect(crown).toBeVisible();
  expect(canvas.pageErrors.filter((err) => !err.message.includes('serviceWorker'))).toEqual([]);
});
