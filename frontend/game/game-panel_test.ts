import { expect, test } from '../testing/canvas_fixtures';
import { loadGameSnapshots } from '../testing/game_fixtures';
import type { GameRecord } from './game-runtime.js';
import type { GamePayload, GameRenderer } from './game-renderer.js';

type GamePanelModule = typeof import('./game-panel.js');
type GameRendererModule = typeof import('./game-renderer.js');

interface PanelTestWindow extends Window {
  editable: boolean;
  renderer: GameRenderer;
  compromised?: boolean;
  micMode?: string;
  micClicks?: number;
  micPressLog?: string[];
  setMicMode?: (mode: string) => void;
}

const PANEL_MODULE_URL = '/static/generated/game/game-panel.js';
const RENDERER_MODULE_URL = '/static/generated/game/game-renderer.js';
const HOTKEYS_MODULE_URL = '/static/generated/canvas/hotkey-controls.js';

const snapshots = loadGameSnapshots();

test('html panel binding, actions, permissions, sizing, and network isolation', async ({
  canvas,
  page,
}) => {
  canvas.allowPageErrors();
  let stateCount = 0;

  await canvas.serveRoute(
    (url) =>
      url.origin === canvas.origin && (url.pathname === '/latest' || url.pathname === '/action'),
    async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname === '/latest') {
        await route.fulfill({ json: snapshots.panel_0 });
        return;
      }
      stateCount = 1;
      await route.fulfill({ json: snapshots.panel_1 });
    },
  );

  await canvas.mount({
    html: '<button id="toggle"></button><div id="root"></div>',
  });

  await page.evaluate(
    async ({ moduleUrl }) => {
      const { createGameRenderer } = await window.__importModule<GameRendererModule>(moduleUrl);
      const win = window as unknown as PanelTestWindow;
      win.editable = true;
      win.renderer = createGameRenderer({
        container: document.querySelector('#root') as HTMLElement,
        toggleButton: document.querySelector('#toggle') as HTMLElement,
        actionUrl: () => '/action',
        canEdit: () => win.editable,
        initiallyOpen: true,
        refresh: () => {},
      });
      const response = await fetch('/latest');
      win.renderer.render((await response.json()) as GamePayload);
    },
    { moduleUrl: RENDERER_MODULE_URL },
  );

  const unsafeConstant =
    '</script><script>parent.compromised = true</script><img src="https://evil.test/injected">';
  const frame = page.frameLocator('iframe.game-html-panel');
  await expect(frame.locator('p')).toHaveText('0');
  await expect(frame.locator('pre')).toHaveText(unsafeConstant);
  await expect(frame.getByRole('img', { name: 'Token' })).toBeVisible();
  await expect(frame.getByRole('img', { name: 'Token' })).toHaveJSProperty('naturalWidth', 32);
  expect(await page.evaluate(() => (window as unknown as PanelTestWindow).compromised === undefined)).toBe(
    true,
  );
  await expect(frame.getByRole('button', { name: 'Unknown action' })).toBeDisabled();
  const canAccessParent = await frame.locator('body').evaluate(() => {
    try {
      return parent.document.body !== null;
    } catch {
      return false;
    }
  });
  expect(canAccessParent).toBe(false);

  // Messages from any other window cannot trigger a named action.
  await page.evaluate(() => {
    window.postMessage({ type: 'game-panel-action', id: 'increment' }, '*');
  });
  await expect(frame.locator('p')).toHaveText('0');

  await frame.getByRole('button', { name: 'Add one' }).click();
  await expect(frame.locator('p')).toHaveText('1');
  await expect(frame.getByRole('img', { name: 'Token' })).toHaveJSProperty('naturalWidth', 32);
  expect(stateCount).toBe(1);

  await page.evaluate(() => {
    const win = window as unknown as PanelTestWindow;
    win.editable = false;
    win.renderer.render();
  });
  await expect(frame.getByRole('button', { name: 'Add one' })).toBeDisabled();

  // Default sizing: 510px panel width, 430px iframe height
  await page.setViewportSize({ width: 1280, height: 1000 });
  const panelBox = await page.locator('.game-panel').boundingBox();
  const frameBox = await page.locator('iframe.game-html-panel').boundingBox();
  expect(panelBox).not.toBeNull();
  expect(frameBox).not.toBeNull();
  expect(Math.round(panelBox!.width)).toBe(510);
  expect(Math.round(frameBox!.height)).toBe(430);

  // Author-controlled sizing within limits (620px width, 540px height)
  await page.evaluate(() => {
    const win = window as unknown as PanelTestWindow;
    win.renderer.render({
      definition_hash: 'custom-size',
      revision: 2,
      state: { count: 1 },
      panel_html:
        '<!doctype html><html><head><style>body { width: 620px; height: 540px; }</style></head><body><p data-panel-text="count"></p></body></html>',
      view: [{ kind: 'column', props: { count: 1 }, children: [], action: null }],
    });
  });
  await expect(frame.locator('p')).toHaveText('1');
  const customPanel = await page.locator('.game-panel').boundingBox();
  const customFrame = await page.locator('iframe.game-html-panel').boundingBox();
  expect(customPanel).not.toBeNull();
  expect(customFrame).not.toBeNull();
  expect(Math.round(customPanel!.width)).toBe(620);
  expect(Math.round(customFrame!.height)).toBe(540);

  // Extreme author sizes are clamped to host bounds (max 960x780, min 280x220)
  await page.evaluate(() => {
    const win = window as unknown as PanelTestWindow;
    win.renderer.render({
      definition_hash: 'oversized',
      revision: 3,
      state: { count: 1 },
      panel_html:
        '<!doctype html><html><head><style>body { width: 2400px; height: 2000px; }</style></head><body><p data-panel-text="count"></p></body></html>',
      view: [{ kind: 'column', props: { count: 1 }, children: [], action: null }],
    });
  });
  await expect(frame.locator('p')).toHaveText('1');
  const oversizedPanel = await page.locator('.game-panel').boundingBox();
  const oversizedFrame = await page.locator('iframe.game-html-panel').boundingBox();
  expect(oversizedPanel).not.toBeNull();
  expect(oversizedFrame).not.toBeNull();
  expect(Math.round(oversizedPanel!.width)).toBe(960);
  expect(Math.round(oversizedFrame!.height)).toBe(780);

  await page.evaluate(() => {
    const win = window as unknown as PanelTestWindow;
    win.renderer.render({
      definition_hash: 'undersized',
      revision: 4,
      state: { count: 1 },
      panel_html:
        '<!doctype html><html><head><style>body { width: 80px; height: 60px; }</style></head><body><p data-panel-text="count"></p></body></html>',
      view: [{ kind: 'column', props: { count: 1 }, children: [], action: null }],
    });
  });
  await expect(frame.locator('p')).toHaveText('1');
  const undersizedPanel = await page.locator('.game-panel').boundingBox();
  const undersizedFrame = await page.locator('iframe.game-html-panel').boundingBox();
  expect(undersizedPanel).not.toBeNull();
  expect(undersizedFrame).not.toBeNull();
  expect(Math.round(undersizedPanel!.width)).toBe(280);
  expect(Math.round(undersizedFrame!.height)).toBe(220);
  expect(canvas.pageErrors.filter((err) => !err.message.includes('serviceWorker'))).toEqual([]);
});

test('canvas hotkeys work after clicking game panel', async ({ canvas, page }) => {
  canvas.allowPageErrors();

  const panelPayload: GamePayload = {
    ...snapshots.panel_0,
    panel_html: `<!doctype html><html><body>
      <p id="status" data-panel-text="count"></p>
      <input id="radio-tab" type="radio" name="hotkey-tab" checked>
      <button data-panel-action="increment" data-panel-disabled="full">Add one</button>
      <button data-panel-action="unknown">Disabled action</button>
    </body></html>`,
  };

  await canvas.serveRoute(
    (url) =>
      url.origin === canvas.origin && (url.pathname === '/latest' || url.pathname === '/action'),
    async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname === '/latest') {
        await route.fulfill({ json: panelPayload });
        return;
      }
      await route.fulfill({ json: snapshots.panel_1 });
    },
  );

  await canvas.mount({
    html: `
      <button id="agent-start-stop-btn" type="button">Banish</button>
      <button id="agent-connect-btn" type="button">Mic On</button>
      <button id="game-state-toggle-btn" type="button"></button>
      <div id="game-state-layer"></div>
      <div id="orator-command-overlay" aria-hidden="true">
        <form id="orator-command-form">
          <input id="orator-command-input" type="text">
          <span id="orator-command-dismiss-hotkey"></span>
          <span id="orator-command-status"></span>
        </form>
      </div>
    `,
    moduleScripts: [
      `
      import { createGameRenderer } from '${RENDERER_MODULE_URL}';
      import { createHotkeyControlsController } from '${HOTKEYS_MODULE_URL}';
      const agentStartStopBtn = document.getElementById('agent-start-stop-btn');
      const agentConnectBtn = document.getElementById('agent-connect-btn');
      window.micMode = 'toggle';
      let micMode = 'toggle';
      let micPressSource = null;
      window.micClicks = 0;
      window.micPressLog = [];
      agentConnectBtn.addEventListener('click', () => { window.micClicks += 1; });
      const beginMicPress = source => {
        micPressSource = source;
        window.micPressLog.push('begin:' + source);
      };
      const releaseMicPress = () => {
        micPressSource = null;
        window.micPressLog.push('release');
      };
      window.setMicMode = mode => { micMode = mode; window.micMode = mode; };
      createHotkeyControlsController({
        isCurrentOrator: () => true,
        getMicMode: () => micMode,
        getMicPressSource: () => micPressSource,
        beginMicPress,
        releaseMicPress,
        agentStartStopBtn,
        agentConnectBtn,
        oratorCommandOverlay: document.getElementById('orator-command-overlay'),
        oratorCommandForm: document.getElementById('orator-command-form'),
        oratorCommandInput: document.getElementById('orator-command-input'),
        oratorCommandStatus: document.getElementById('orator-command-status'),
        dismissHotkeyDisplay: document.getElementById('orator-command-dismiss-hotkey'),
        getTheaterId: () => 'test',
        stopSceneSpeech: () => {},
        onRebindStart: () => {},
      });
      const renderer = createGameRenderer({
        container: document.getElementById('game-state-layer'),
        toggleButton: document.getElementById('game-state-toggle-btn'),
        actionUrl: () => '/action',
        canEdit: () => true,
        initiallyOpen: true,
        refresh: () => {},
      });
      renderer.render(await (await fetch('/latest')).json());
      window.__hotkeysReady = true;
      `,
    ],
  });

  await page.waitForFunction(() => (window as unknown as { __hotkeysReady?: boolean }).__hotkeysReady === true);

  const frame = page.frameLocator('iframe.game-html-panel');
  await expect(frame.locator('#status')).toHaveText('0');

  // Clicking inside the sandboxed game panel moves focus into the iframe.
  await frame.locator('#status').click();
  expect(await page.evaluate(() => document.activeElement?.className)).toBe('game-html-panel');

  // Spoofed key messages from any other window must be ignored.
  await page.evaluate(() => {
    window.postMessage(
      { type: 'game-panel-key', eventType: 'keydown', key: ' ', code: 'Space', ctrlKey: true },
      '*',
    );
  });
  expect(
    await page.evaluate(() =>
      document.getElementById('orator-command-overlay')?.classList.contains('active'),
    ),
  ).toBe(false);

  // Text hotkey (Ctrl+Space) still opens and focuses the Orator command input.
  await page.keyboard.press('Control+Space');
  await page.waitForFunction(() =>
    document.getElementById('orator-command-overlay')?.classList.contains('active'),
  );
  await page.waitForFunction(() => document.activeElement?.id === 'orator-command-input');
  await page.keyboard.type('look around');
  await expect(page.locator('#orator-command-input')).toHaveValue('look around');
  await page.keyboard.press('Escape');
  await page.waitForFunction(
    () => !document.getElementById('orator-command-overlay')?.classList.contains('active'),
  );

  // Click inside the iframe again (a disabled button) and trigger the mic hotkey (Shift+Space).
  await frame.getByRole('button', { name: 'Disabled action' }).click({ force: true });
  expect(await page.evaluate(() => document.activeElement?.className)).toBe('game-html-panel');
  await page.keyboard.press('Shift+Space');
  await page.waitForFunction(() => (window as unknown as PanelTestWindow).micClicks === 1);

  // Push-to-talk keydown and keyup must both forward from the iframe.
  await page.evaluate(() => {
    (window as unknown as PanelTestWindow).setMicMode?.('push-to-talk');
  });
  await frame.locator('#status').click();
  await page.keyboard.down('Shift');
  await page.keyboard.down('Space');
  await page.waitForFunction(() =>
    (window as unknown as PanelTestWindow).micPressLog?.includes('begin:hotkey'),
  );
  await page.keyboard.up('Space');
  await page.keyboard.up('Shift');
  await page.waitForFunction(() =>
    (window as unknown as PanelTestWindow).micPressLog?.includes('release'),
  );
  expect(await page.evaluate(() => (window as unknown as PanelTestWindow).micPressLog)).toEqual([
    'begin:hotkey',
    'release',
  ]);

  // Radio/checkbox inputs used for local CSS controls still forward canvas hotkeys.
  await frame.locator('#radio-tab').focus();
  await page.keyboard.down('Shift');
  await page.keyboard.down('Space');
  await page.waitForFunction(() => (window as unknown as PanelTestWindow).micPressLog?.length === 3);
  await page.keyboard.up('Space');
  await page.keyboard.up('Shift');
  await page.waitForFunction(() => (window as unknown as PanelTestWindow).micPressLog?.length === 4);
  expect(canvas.pageErrors.filter((err) => !err.message.includes('serviceWorker'))).toEqual([]);
});

test('html panel reuses iframe across updates so pure CSS radio tabs and details persist locally', async ({
  canvas,
  page,
}) => {
  canvas.allowPageErrors();
  let actionCount = 0;

  const tabbedHtml = `<!doctype html><html><head><style>
    .tab-radio { position: absolute; width: 1px; height: 1px; opacity: 0; }
    .tab-pane { display: none; }
    #tab-combat:checked ~ .pane-combat,
    #tab-loadout:checked ~ .pane-loadout,
    #tab-rules:checked ~ .pane-rules { display: block; }
  </style></head><body>
    <main>
      <input class="tab-radio" type="radio" name="console-tab" id="tab-combat" checked>
      <input class="tab-radio" type="radio" name="console-tab" id="tab-loadout">
      <input class="tab-radio" type="radio" name="console-tab" id="tab-rules">
      <nav aria-label="Console tabs">
        <label for="tab-combat">Combat</label>
        <label for="tab-loadout">Loadout</label>
        <label for="tab-rules">Rules</label>
      </nav>
      <section class="tab-pane pane-combat" aria-label="Combat">
        <p id="count" data-panel-text="count"></p>
        <button data-panel-action="increment">Add one</button>
      </section>
      <section class="tab-pane pane-loadout" aria-label="Loadout">
        <p>Loadout inventory</p>
        <p id="loadout-count" data-panel-text="count"></p>
        <details id="reserve-details">
          <summary>Reserve notes</summary>
          <p>Stored details</p>
        </details>
        <button data-panel-action="increment">Loadout action</button>
      </section>
      <section class="tab-pane pane-rules" aria-label="Rules">
        <p>Game rules</p>
      </section>
    </main>
  </body></html>`;

  const rev0: GamePayload = {
    ...snapshots.panel_0,
    definition_hash: 'tabbed-v1',
    panel_html: tabbedHtml,
  };
  const rev1: GamePayload = {
    ...snapshots.panel_1,
    definition_hash: 'tabbed-v1',
    panel_html: tabbedHtml,
  };
  const otherDef: GamePayload = {
    ...snapshots.panel_1,
    definition_hash: 'tabbed-v2',
    revision: 0,
    panel_html: tabbedHtml,
  };

  await canvas.serveRoute(
    (url) => url.origin === canvas.origin && url.pathname === '/action',
    async (route) => {
      actionCount += 1;
      await route.fulfill({ json: rev1 });
    },
  );

  await canvas.mount({
    html: '<button id="toggle"></button><div id="root"></div>',
  });

  await page.evaluate(
    async ({ moduleUrl, initialJson }) => {
      const { createGameRenderer } = await window.__importModule<GameRendererModule>(moduleUrl);
      const win = window as unknown as PanelTestWindow & { initialFrame?: HTMLIFrameElement | null };
      win.editable = true;
      win.renderer = createGameRenderer({
        container: document.querySelector('#root') as HTMLElement,
        toggleButton: document.querySelector('#toggle') as HTMLElement,
        actionUrl: () => '/action',
        canEdit: () => win.editable,
        initiallyOpen: true,
        refresh: () => {},
      });
      win.renderer.render(JSON.parse(initialJson) as GamePayload);
      win.initialFrame = document.querySelector<HTMLIFrameElement>('iframe.game-html-panel');
    },
    { moduleUrl: RENDERER_MODULE_URL, initialJson: JSON.stringify(rev0) },
  );

  const frame = page.frameLocator('iframe.game-html-panel');
  await expect(frame.locator('#tab-combat')).toBeChecked();
  await expect(frame.getByText('Loadout inventory')).toBeHidden();
  await expect(frame.getByText('Game rules')).toBeHidden();

  // Clicking Loadout label switches panes via CSS without hitting /action.
  await frame.locator('label[for="tab-loadout"]').click();
  expect(actionCount).toBe(0);
  await expect(frame.locator('#tab-loadout')).toBeChecked();
  await expect(frame.getByText('Loadout inventory')).toBeVisible();
  await expect(frame.locator('#count')).toBeHidden();

  // Expand <details> inside the iframe and submit a server action; same iframe is reused.
  await frame.locator('#reserve-details summary').click();
  await expect(frame.locator('#reserve-details')).toHaveAttribute('open', '');
  await frame.getByRole('button', { name: 'Loadout action' }).click();
  await expect(frame.locator('#loadout-count')).toHaveText('1');
  expect(actionCount).toBe(1);
  expect(
    await page.evaluate(() => {
      const win = window as unknown as PanelTestWindow & { initialFrame?: HTMLIFrameElement | null };
      return document.querySelector('iframe.game-html-panel') === win.initialFrame;
    }),
  ).toBe(true);
  await expect(frame.locator('#tab-loadout')).toBeChecked();
  await expect(frame.locator('#reserve-details')).toHaveAttribute('open', '');

  // Switching to read-only reuses the same iframe, removes drag controls, disables actions, and keeps tabs working.
  await page.evaluate(() => {
    const win = window as unknown as PanelTestWindow;
    win.editable = false;
    win.renderer.render();
  });
  await expect(page.locator('.game-move')).toHaveCount(0);
  await expect(frame.getByRole('button', { name: 'Loadout action' })).toBeDisabled();
  expect(
    await page.evaluate(() => {
      const win = window as unknown as PanelTestWindow & { initialFrame?: HTMLIFrameElement | null };
      return document.querySelector('iframe.game-html-panel') === win.initialFrame;
    }),
  ).toBe(true);
  await frame.locator('label[for="tab-rules"]').click();
  await expect(frame.locator('#tab-rules')).toBeChecked();
  await expect(frame.getByText('Game rules')).toBeVisible();

  // Toggling the panel closed and back open preserves the reused iframe and selected tab.
  const panel = page.locator('.game-panel');
  await page.locator('#toggle').click();
  await expect(panel).toBeHidden();
  await page.locator('#toggle').click();
  await expect(panel).toBeVisible();
  expect(
    await page.evaluate(() => {
      const win = window as unknown as PanelTestWindow & { initialFrame?: HTMLIFrameElement | null };
      return document.querySelector('iframe.game-html-panel') === win.initialFrame;
    }),
  ).toBe(true);
  await expect(frame.locator('#tab-rules')).toBeChecked();

  // Changing definition_hash replaces the iframe and resets tab and details state.
  await page.evaluate((nextJson) => {
    (window as unknown as PanelTestWindow).renderer.render(JSON.parse(nextJson) as GamePayload);
  }, JSON.stringify(otherDef));
  expect(
    await page.evaluate(() => {
      const win = window as unknown as PanelTestWindow & { initialFrame?: HTMLIFrameElement | null };
      return document.querySelector('iframe.game-html-panel') === win.initialFrame;
    }),
  ).toBe(false);
  await expect(frame.locator('#tab-combat')).toBeChecked();
  await expect(frame.locator('#count')).toBeVisible();
  await expect(frame.locator('#reserve-details')).not.toHaveAttribute('open', '');
  expect(canvas.pageErrors.filter((err) => !err.message.includes('serviceWorker'))).toEqual([]);
});

test('data-panel-form merges radio integer and text fields into panel action arguments', async ({
  canvas,
  page,
}) => {
  canvas.allowPageErrors();
  const receivedBodies: Array<Record<string, unknown>> = [];

  const formHtml = `<!doctype html><html><body>
    <div data-panel-form="increment">
      <label><input type="radio" name="recipient" value="2" data-panel-int="true" required>Bob</label>
      <input type="text" name="body" maxlength="280" placeholder="Whisper..." required data-panel-disabled="full">
      <button data-panel-action="increment" data-panel-disabled="full">Send Whisper</button>
    </div>
  </body></html>`;

  const rev0: GamePayload = {
    ...snapshots.panel_0,
    definition_hash: 'form-panel-v1',
    panel_html: formHtml,
  };
  const rev1View = snapshots.panel_1.view ?? [];
  const rev1: GamePayload = {
    ...snapshots.panel_1,
    definition_hash: 'form-panel-v1',
    panel_html: formHtml,
    view: [
      {
        ...rev1View[0],
        props: { ...rev1View[0].props, full: true },
      },
    ],
  };

  await canvas.serveRoute(
    (url) => url.origin === canvas.origin && url.pathname === '/action',
    async (route) => {
      receivedBodies.push(route.request().postDataJSON() as Record<string, unknown>);
      await route.fulfill({ json: rev1 });
    },
  );

  await canvas.mount({
    html: '<button id="toggle"></button><div id="root"></div>',
  });

  await page.evaluate(
    async ({ moduleUrl, initialJson }) => {
      const { createGameRenderer } = await window.__importModule<GameRendererModule>(moduleUrl);
      const win = window as unknown as PanelTestWindow;
      win.editable = true;
      win.renderer = createGameRenderer({
        container: document.querySelector('#root') as HTMLElement,
        toggleButton: document.querySelector('#toggle') as HTMLElement,
        actionUrl: () => '/action',
        canEdit: () => win.editable,
        refresh: async () => {},
      });
      win.renderer.render(JSON.parse(initialJson) as GamePayload);
    },
    {
      moduleUrl: RENDERER_MODULE_URL,
      initialJson: JSON.stringify(rev0),
    },
  );

  await page.locator('#toggle').click();
  const frame = page.frameLocator('iframe.game-html-panel');
  const textInput = frame.locator('input[name="body"]');
  const radioInput = frame.locator('input[name="recipient"][value="2"]');
  const sendBtn = frame.getByRole('button', { name: 'Send Whisper' });

  await radioInput.check();
  await textInput.fill('  Meet me before Subterfuge  ');
  await sendBtn.click();

  await expect.poll(() => receivedBodies.length).toBe(1);
  expect(receivedBodies[0].arguments).toEqual({
    amount: 1,
    recipient: 2,
    body: 'Meet me before Subterfuge',
  });
  await expect(textInput).toHaveValue('');
  await expect(textInput).toBeDisabled();
  await expect(sendBtn).toBeDisabled();
  expect(canvas.pageErrors.filter((err) => !err.message.includes('serviceWorker'))).toEqual([]);
});

test('panel repeat preserves focus/DOM identity, enforces cap, binds args, and updates safe visuals', async ({
  canvas,
  page,
}) => {
  canvas.allowPageErrors();
  const receivedBodies: Array<Record<string, unknown>> = [];

  const circleSvg =
    'data:image/svg+xml;base64,' +
    Buffer.from(
      '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"><circle cx="8" cy="8" r="6" fill="teal"/></svg>',
    ).toString('base64');
  const squareSvg =
    'data:image/svg+xml;base64,' +
    Buffer.from(
      '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"><rect x="2" y="2" width="12" height="12" fill="coral"/></svg>',
    ).toString('base64');

  const dynamicHtml = `<!doctype html><html><head><style>
    .item-row { display: flex; gap: 6px; align-items: center; }
    .active { outline: 2px solid gold; }
  </style></head><body>
    <div id="list">
      <template data-panel-repeat="items" data-panel-key="id">
        <div class="item-row" data-panel-class="cls" data-panel-style-background="bg" data-panel-style-opacity="bad_style">
          <img class="icon" data-panel-src="icon" alt="Icon" width="16" height="16">
          <span class="label" data-panel-text="label"></span>
          <input class="note" type="text" name="note" placeholder="note">
          <button class="pick" data-panel-action-bind="act" data-panel-args="args" data-panel-arg-slot="slot" data-panel-attr-aria-pressed="selected">Pick</button>
          <template data-panel-repeat="tags">
            <span class="tag" data-panel-text="."></span>
          </template>
        </div>
      </template>
    </div>
    <svg id="meter" viewBox="0 0 100 12" width="100" height="12">
      <rect id="meter-bar" x="0" y="1" height="10" data-panel-attr-width="meter_w" data-panel-attr-fill="meter_fill"></rect>
      <text id="meter-text" x="50" y="10" text-anchor="middle" data-panel-text="meter_label"></text>
    </svg>
    <div id="cap-list">
      <template data-panel-repeat="many">
        <span class="cap-item" data-panel-text="."></span>
      </template>
    </div>
  </body></html>`;

  const makePayload = (
    revision: number,
    items: GameRecord[],
    meterW: number,
    meterFill: string,
    manyCount: number,
  ): GamePayload => ({
    definition_hash: 'dynamic-directives-v1',
    revision,
    state: { count: revision },
    panel_html: dynamicHtml,
    panel_assets: { 'icons/circle.svg': circleSvg, 'icons/square.svg': squareSvg },
    view: [
      {
        kind: 'column',
        props: {
          items,
          meter_w: meterW,
          meter_fill: meterFill,
          meter_label: `${meterW}%`,
          many: Array.from({ length: manyCount }, (_, i) => i),
        },
        children: [
          {
            kind: 'button',
            props: { id: 'pick_item' },
            children: [],
            action: { name: 'add', arguments: { amount: 1 }, confirmation: '', permission: 'orator' },
          },
          {
            kind: 'button',
            props: { id: 'disabled_item' },
            children: [],
            action: { name: 'missing', arguments: {}, confirmation: '', permission: 'orator' },
          },
        ],
        action: null,
      },
    ],
  });

  const rev0 = makePayload(
    0,
    [
      {
        id: 'alpha',
        label: 'Alpha',
        icon: 'game/icons/circle.svg',
        cls: ['active', 'bad class!'],
        bg: 'rgb(20, 30, 40)',
        bad_style: 'url(https://evil.test/x)',
        act: 'pick_item',
        args: { item: 'alpha', extra: null },
        slot: 0,
        selected: true,
        tags: ['t1', 't2'],
      },
      {
        id: 'beta',
        label: 'Beta',
        icon: 'https://evil.test/nope.svg',
        cls: { active: false },
        bg: '',
        bad_style: '',
        act: 'pick_item',
        args: { item: 'beta' },
        slot: 1,
        selected: false,
        tags: ['t3'],
      },
    ],
    40,
    '#2f6f5e',
    300,
  );

  const rev1 = makePayload(
    1,
    [
      {
        id: 'beta',
        label: 'Beta Updated',
        icon: 'icons/square.svg',
        cls: 'active',
        bg: '',
        bad_style: '',
        act: 'pick_item',
        args: { item: 'beta' },
        slot: 0,
        selected: false,
        tags: ['t3', 't4'],
      },
      {
        id: 'alpha',
        label: 'Alpha Updated',
        icon: 'icons/circle.svg',
        cls: '',
        bg: 'rgb(20, 30, 40)',
        bad_style: '',
        act: 'pick_item',
        args: { item: 'alpha' },
        slot: 1,
        selected: false,
        tags: ['t1'],
      },
    ],
    75,
    'url(#evil)',
    0,
  );

  await canvas.serveRoute(
    (url) => url.origin === canvas.origin && url.pathname === '/action',
    async (route) => {
      receivedBodies.push(route.request().postDataJSON() as Record<string, unknown>);
      await route.fulfill({ json: rev1 });
    },
  );

  await canvas.mount({ html: '<button id="toggle"></button><div id="root"></div>' });
  await page.evaluate(
    async ({ moduleUrl, initialJson }) => {
      const { createGameRenderer } = await window.__importModule<GameRendererModule>(moduleUrl);
      const win = window as unknown as PanelTestWindow;
      win.editable = true;
      win.renderer = createGameRenderer({
        container: document.querySelector('#root') as HTMLElement,
        toggleButton: document.querySelector('#toggle') as HTMLElement,
        actionUrl: () => '/action',
        canEdit: () => win.editable,
        initiallyOpen: true,
        refresh: () => {},
      });
      win.renderer.render(JSON.parse(initialJson) as GamePayload);
    },
    { moduleUrl: RENDERER_MODULE_URL, initialJson: JSON.stringify(rev0) },
  );

  const frame = page.frameLocator('iframe.game-html-panel');
  await expect(frame.locator('.item-row')).toHaveCount(2);
  await expect(frame.locator('.cap-item')).toHaveCount(256);
  await expect(frame.locator('.item-row').nth(0)).toHaveClass('item-row active');
  await expect(frame.locator('.item-row').nth(0).locator('img.icon')).toBeVisible();
  await expect(frame.locator('.item-row').nth(0).locator('img.icon')).toHaveJSProperty('naturalWidth', 16);
  // Unknown / external URL is rejected and hidden.
  await expect(frame.locator('.item-row').nth(1).locator('img.icon')).toBeHidden();
  await expect(frame.locator('.item-row').nth(1).locator('img.icon')).not.toHaveAttribute('src');
  // Unsafe style value is rejected.
  expect(
    await frame.locator('.item-row').nth(0).evaluate((el) => (el as HTMLElement).style.opacity),
  ).toBe('');
  await expect(frame.locator('#meter-bar')).toHaveAttribute('width', '40');
  await expect(frame.locator('#meter-bar')).toHaveAttribute('fill', '#2f6f5e');
  await expect(frame.locator('#meter-text')).toHaveText('40%');
  await expect(frame.locator('.item-row').nth(0).locator('.tag')).toHaveText(['t1', 't2']);
  await expect(frame.locator('.item-row').nth(0).locator('button.pick')).toHaveAttribute(
    'aria-pressed',
    'true',
  );

  // Type into Alpha's input and record DOM identity before reorder + update.
  await frame.locator('.item-row').nth(0).locator('input.note').fill('keep me');
  await frame.locator('.item-row').nth(0).evaluate((el) => {
    (el as HTMLElement & { __marker?: string }).__marker = 'alpha-node';
  });

  // Trigger parameterized action click on Alpha -> server returns reordered rev1.
  await frame.locator('.item-row').nth(0).locator('button.pick').click();
  await expect.poll(() => receivedBodies.length).toBe(1);
  expect(receivedBodies[0].arguments).toEqual({
    amount: 1,
    item: 'alpha',
    extra: null,
    slot: 0,
  });

  await expect(frame.locator('.item-row').nth(0).locator('.label')).toHaveText('Beta Updated');
  await expect(frame.locator('.item-row').nth(0).locator('img.icon')).toBeVisible();
  await expect(frame.locator('.item-row').nth(1).locator('.label')).toHaveText('Alpha Updated');
  // Alpha DOM node and local input value survived reorder in place.
  expect(
    await frame.locator('.item-row').nth(1).evaluate(
      (el) => (el as HTMLElement & { __marker?: string }).__marker,
    ),
  ).toBe('alpha-node');
  await expect(frame.locator('.item-row').nth(1).locator('input.note')).toHaveValue('keep me');
  await expect(frame.locator('.item-row').nth(0).locator('.tag')).toHaveText(['t3', 't4']);
  await expect(frame.locator('.item-row').nth(1).locator('.tag')).toHaveText(['t1']);
  // Safe SVG attr updated; unsafe url(#evil) ignored (retains prior fill).
  await expect(frame.locator('#meter-bar')).toHaveAttribute('width', '75');
  await expect(frame.locator('#meter-bar')).toHaveAttribute('fill', '#2f6f5e');
  await expect(frame.locator('#meter-text')).toHaveText('75%');
  await expect(frame.locator('.cap-item')).toHaveCount(0);
  expect(canvas.pageErrors.filter((err) => !err.message.includes('serviceWorker'))).toEqual([]);
});

test('panel repeat handles key collisions, SVG hidden, and 16-key arg override', async ({
  canvas,
  page,
}) => {
  canvas.allowPageErrors();
  const receivedBodies: Array<Record<string, unknown>> = [];
  const html = `<!doctype html><html><body>
    <div id="dupes">
      <template data-panel-repeat="dupes" data-panel-key="id">
        <span class="dup" data-panel-text="label"></span>
      </template>
    </div>
    <svg id="svg" viewBox="0 0 20 20" width="20" height="20">
      <circle id="dot" cx="10" cy="10" r="6" fill="red" data-panel-hidden="hide_dot"></circle>
    </svg>
    <button id="override" data-panel-action="pick" data-panel-args="base_args" data-panel-arg-k1="override_val">Send</button>
  </body></html>`;

  const baseArgs: Record<string, string> = {};
  for (let i = 1; i <= 16; i += 1) baseArgs[`k${i}`] = `v${i}`;

  const make = (rev: number, dupes: Array<{ id: string; label: string }>, hideDot: boolean): GamePayload => ({
    definition_hash: 'edge-cases-v1',
    revision: rev,
    state: { count: rev },
    panel_html: html,
    view: [
      {
        kind: 'column',
        props: { dupes, hide_dot: hideDot, base_args: baseArgs, override_val: 'NEW' },
        children: [
          {
            kind: 'button',
            props: { id: 'pick' },
            children: [],
            action: { name: 'add', arguments: {}, confirmation: '', permission: 'orator' },
          },
        ],
        action: null,
      },
    ],
  });

  await canvas.serveRoute(
    (url) => url.origin === canvas.origin && url.pathname === '/action',
    async (route) => {
      receivedBodies.push(route.request().postDataJSON() as Record<string, unknown>);
      await route.fulfill({ json: make(1, [{ id: 'a', label: 'only' }], true) });
    },
  );

  await canvas.mount({ html: '<button id="toggle"></button><div id="root"></div>' });
  await page.evaluate(
    async ({ moduleUrl, initialJson }) => {
      const { createGameRenderer } = await window.__importModule<GameRendererModule>(moduleUrl);
      const win = window as unknown as PanelTestWindow;
      win.editable = true;
      win.renderer = createGameRenderer({
        container: document.querySelector('#root') as HTMLElement,
        toggleButton: document.querySelector('#toggle') as HTMLElement,
        actionUrl: () => '/action',
        canEdit: () => win.editable,
        initiallyOpen: true,
        refresh: () => {},
      });
      win.renderer.render(JSON.parse(initialJson) as GamePayload);
    },
    {
      moduleUrl: RENDERER_MODULE_URL,
      initialJson: JSON.stringify(
        make(0, [{ id: 'a', label: 'first' }, { id: 'a#2', label: 'second' }, { id: 'a', label: 'third' }], false),
      ),
    },
  );

  const frame = page.frameLocator('iframe.game-html-panel');
  await expect(frame.locator('.dup')).toHaveText(['first', 'second', 'third']);
  await expect(frame.locator('#dot')).not.toHaveAttribute('hidden', '');

  await frame.locator('#override').click();
  await expect.poll(() => receivedBodies.length).toBe(1);
  expect((receivedBodies[0].arguments as Record<string, unknown>).k1).toBe('NEW');
  expect((receivedBodies[0].arguments as Record<string, unknown>).k16).toBe('v16');

  // After shrinking colliding list from 3 -> 1, zero orphan nodes remain.
  await expect(frame.locator('.dup')).toHaveText(['only']);
  await expect(frame.locator('#dot')).toHaveAttribute('hidden', '');
  expect(canvas.pageErrors.filter((err) => !err.message.includes('serviceWorker'))).toEqual([]);
});
