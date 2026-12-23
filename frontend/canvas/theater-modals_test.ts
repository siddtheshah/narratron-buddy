import fs from 'node:fs';
import path from 'node:path';
import { CANVAS_ORIGIN, expect, TEMPLATES_DIR, test } from '../testing/canvas_fixtures';

type CollabBarModule = typeof import('/static/generated/canvas/collab-bar.js');
type CollabBarController = import('/static/generated/canvas/collab-bar.js').CollabBarController;
type TheaterModalsModule = typeof import('/static/generated/canvas/theater-modals.js');
type TheaterModalsController =
  import('/static/generated/canvas/theater-modals.js').TheaterModalsController;

interface TheaterModalsHarnessWindow extends Window {
  collabBar?: CollabBarController;
  theaterModals?: TheaterModalsController;
  actionLog: string[];
  oratorCommandOpen: boolean;
  micConfigOpen: boolean;
  oratorHowtoOpen: boolean;
  clipShareOpen: boolean;
}

const COLLAB_BAR_URL = '/static/generated/canvas/collab-bar.js';
const THEATER_MODALS_URL = '/static/generated/canvas/theater-modals.js';

function loadModalsHtml(): string {
  const template = fs.readFileSync(path.join(TEMPLATES_DIR, 'canvas.html'), 'utf-8');
  const pulloutStart = template.indexOf('    <!-- Pullout Navigation & Help Menu Drawer -->');
  const pulloutEnd = template.indexOf('    <div id="report-theater-modal"', pulloutStart);
  const viewerGuideStart = template.indexOf('    <!-- Viewer Collaboration Guide Modal -->');
  const viewerGuideEnd = template.indexOf('    <!-- Baton Menu -->', viewerGuideStart);
  const configStart = template.indexOf('    <!-- Theater Settings Modal -->');
  const configEnd = template.indexOf('    <link rel="stylesheet"', configStart);

  if (
    pulloutStart < 0 ||
    pulloutEnd <= pulloutStart ||
    viewerGuideStart < 0 ||
    viewerGuideEnd <= viewerGuideStart ||
    configStart < 0 ||
    configEnd <= configStart
  ) {
    throw new Error('Could not locate expected modal sections in templates/canvas.html');
  }

  return `
    <button id="menu-left-toggle-btn" type="button" aria-label="Open Menu">Menu</button>
    <button id="share-theater-btn" type="button">Share</button>
    <button id="clip-share-btn" type="button">Clip</button>
    <button id="obs-theater-btn" type="button">OBS</button>
    <div id="suggestions-toggle-btn" style="display: none;">Suggestions</div>
    <div id="sticky-notes-toggle-btn" style="display: none;">Stickies</div>
    <div id="viewer-collab-bar" style="display: none;">
      <span id="viewer-collab-bar-status"></span>
      <button id="viewer-collab-guide-btn" type="button">Guide</button>
    </div>
    ${template.slice(pulloutStart, pulloutEnd)}
    ${template.slice(viewerGuideStart, viewerGuideEnd)}
    ${template.slice(configStart, configEnd)}
  `;
}

const MODALS_HTML = loadModalsHtml();

async function mountModalsHarness(
  canvas: Parameters<Parameters<typeof test>[2]>[0]['canvas'],
  options: {
    theaterId?: string | null;
    localStorage?: Readonly<Record<string, string>>;
    adventureDelayMs?: number;
  } = {},
): Promise<void> {
  const theaterId = options.theaterId ?? 'stage-alpha';
  await canvas.mount({
    urlPath: '/canvas',
    query: theaterId ? `?theater_id=${encodeURIComponent(theaterId)}` : '',
    stylesheets: ['/static/css/canvas.css'],
    inlineStyles: ['* { transition: none !important; }'],
    localStorage: options.localStorage,
    html: MODALS_HTML,
  });

  await canvas.page.evaluate(
    async ({ collabUrl, modalsUrl, tid, adventureDelayMs }) => {
      const { createCollabBarController } =
        await window.__importModule<CollabBarModule>(collabUrl);
      const { createTheaterModalsController } =
        await window.__importModule<TheaterModalsModule>(modalsUrl);

      const win = window as unknown as TheaterModalsHarnessWindow;
      win.actionLog = [];
      win.oratorCommandOpen = false;
      win.micConfigOpen = false;
      win.oratorHowtoOpen = false;
      win.clipShareOpen = false;

      document.getElementById('share-theater-btn')?.addEventListener('click', () => {
        win.actionLog.push('share-btn-clicked');
      });
      document.getElementById('clip-share-btn')?.addEventListener('click', () => {
        win.actionLog.push('clip-btn-clicked');
      });
      document.getElementById('obs-theater-btn')?.addEventListener('click', () => {
        win.actionLog.push('obs-btn-clicked');
      });

      const collabBar = createCollabBarController({
        theaterId: tid,
        bar: document.getElementById('viewer-collab-bar'),
        barStatus: document.getElementById('viewer-collab-bar-status'),
        guideBtn: document.getElementById('viewer-collab-guide-btn'),
        guideModal: document.getElementById('viewer-collab-guide-modal'),
        guideCloseBtn: document.getElementById('viewer-collab-guide-close-btn'),
        guideAckBtn: document.getElementById('viewer-collab-guide-ack-btn'),
        guideStatus: document.getElementById('viewer-collab-status'),
        isOrator: () => false,
        isCollabEnabled: () => true,
      });
      win.collabBar = collabBar;

      win.theaterModals = createTheaterModalsController({
        theaterId: tid,
        pulloutOverlay: document.getElementById('pullout-overlay'),
        menuLeftToggleBtn: document.getElementById('menu-left-toggle-btn'),
        pulloutCloseBtn: document.getElementById('pullout-close-btn'),
        menuItemHowto: document.getElementById('menu-item-howto'),
        menuItemShare: document.getElementById('menu-item-share'),
        menuItemClip: document.getElementById('menu-item-clip'),
        menuItemObs: document.getElementById('menu-item-obs'),
        menuItemTheaterBuilder: document.getElementById(
          'menu-item-theater-builder',
        ) as HTMLAnchorElement | null,
        suggestionsToggleBtn: document.getElementById('suggestions-toggle-btn'),
        stickyNotesToggleBtn: document.getElementById('sticky-notes-toggle-btn'),
        shareTheaterBtn: document.getElementById('share-theater-btn'),
        clipShareBtn: document.getElementById('clip-share-btn'),
        obsTheaterBtn: document.getElementById('obs-theater-btn'),
        onOpenOratorHowto: () => win.actionLog.push('open-howto'),
        collabGuide: collabBar,
        adventureGuideModal: document.getElementById('adventure-guide-modal'),
        menuItemAdventureGuide: document.getElementById('menu-item-adventure-guide'),
        adventureGuideCloseBtn: document.getElementById('adventure-guide-close-btn'),
        adventureGuideAckBtn: document.getElementById('adventure-guide-ack-btn'),
        adventureGuideAutoOpenDelayMs: adventureDelayMs,
        theaterConfigModal: document.getElementById('theater-config-modal'),
        menuItemTheaterConfig: document.getElementById('menu-item-theater-config'),
        configModalCloseBtn: document.getElementById(
          'config-modal-close-btn',
        ) as HTMLButtonElement | null,
        configModalDoneBtn: document.getElementById(
          'config-modal-done-btn',
        ) as HTMLButtonElement | null,
        configModalReloadBtn: document.getElementById(
          'config-modal-reload-btn',
        ) as HTMLButtonElement | null,
        theaterConfigSearchInput: document.getElementById(
          'theater-config-search',
        ) as HTMLInputElement | null,
        theaterConfigSearchClearBtn: document.getElementById(
          'theater-config-search-clear',
        ) as HTMLButtonElement | null,
        theaterConfigChips: document.getElementById('theater-config-chips'),
        theaterConfigList: document.getElementById('theater-config-list'),
        isOratorCommandOpen: () => win.oratorCommandOpen,
        closeOratorCommand: () => {
          win.oratorCommandOpen = false;
          win.actionLog.push('close-orator-command');
        },
        isMicConfigOpen: () => win.micConfigOpen,
        closeMicConfigModal: () => {
          win.micConfigOpen = false;
          win.actionLog.push('close-mic-config');
        },
        isOratorHowtoOpen: () => win.oratorHowtoOpen,
        closeOratorHowtoModal: () => {
          win.oratorHowtoOpen = false;
          win.actionLog.push('close-orator-howto');
        },
        isClipShareOpen: () => win.clipShareOpen,
        closeClipShareModal: () => {
          win.clipShareOpen = false;
          win.actionLog.push('close-clip-share');
        },
      });
    },
    {
      collabUrl: COLLAB_BAR_URL,
      modalsUrl: THEATER_MODALS_URL,
      tid: theaterId,
      adventureDelayMs: options.adventureDelayMs ?? 30,
    },
  );
}

test('pullout drawer opens/closes via button, backdrop, Escape, and triggers menu actions and role visibility', async ({
  canvas,
  page,
}) => {
  await mountModalsHarness(canvas);

  const overlay = page.locator('#pullout-overlay');
  const toggleBtn = page.locator('#menu-left-toggle-btn');

  // Open & close via close button
  await toggleBtn.click();
  await expect(overlay).toHaveClass(/active/);
  await expect(overlay).toHaveAttribute('aria-hidden', 'false');
  await page.locator('#pullout-close-btn').click();
  await expect(overlay).not.toHaveClass(/active/);
  await expect(overlay).toHaveAttribute('aria-hidden', 'true');

  // Open & close via backdrop click
  await toggleBtn.click();
  await expect(overlay).toHaveClass(/active/);
  await overlay.click({ position: { x: 1180, y: 20 } });
  await expect(overlay).not.toHaveClass(/active/);

  // Open & close via Escape
  await toggleBtn.click();
  await expect(overlay).toHaveClass(/active/);
  await page.keyboard.press('Escape');
  await expect(overlay).not.toHaveClass(/active/);

  // Menu items close pullout and delegate to actions
  for (const itemId of ['#menu-item-howto', '#menu-item-share', '#menu-item-clip', '#menu-item-obs']) {
    await toggleBtn.click();
    await expect(overlay).toHaveClass(/active/);
    await page.locator(itemId).click();
    await expect(overlay).not.toHaveClass(/active/);
  }

  expect(
    await page.evaluate(() => (window as unknown as TheaterModalsHarnessWindow).actionLog),
  ).toEqual(['open-howto', 'share-btn-clicked', 'clip-btn-clicked', 'obs-btn-clicked']);

  // Owner menu visibility & corner-controls role visibility helpers
  await page.evaluate(() => {
    const modals = (window as unknown as TheaterModalsHarnessWindow).theaterModals!;
    modals.applyOwnerMenuVisibility(true);
    modals.applyCornerControlsRoleVisibility(true);
  });
  const builderLink = page.locator('#menu-item-theater-builder');
  await expect(builderLink).toHaveCSS('display', 'flex');
  await expect(builderLink).toHaveAttribute('href', '/theater-editor?theater_id=stage-alpha');
  await expect(page.locator('#suggestions-toggle-btn')).toHaveCSS('display', 'flex');
  await expect(page.locator('#sticky-notes-toggle-btn')).toHaveCSS('display', 'flex');

  await page.evaluate(() => {
    const modals = (window as unknown as TheaterModalsHarnessWindow).theaterModals!;
    modals.applyOwnerMenuVisibility(false);
    modals.applyCornerControlsRoleVisibility(false);
  });
  await expect(builderLink).toHaveCSS('display', 'none');
  await expect(page.locator('#suggestions-toggle-btn')).toHaveCSS('display', 'none');
  await expect(page.locator('#sticky-notes-toggle-btn')).toHaveCSS('display', 'none');
});

test('adventure guide auto-opens once per theater, persists seen flags, and reopens from pullout menu', async ({
  canvas,
  page,
}) => {
  await mountModalsHarness(canvas, { theaterId: 'adventure-keep', adventureDelayMs: 20 });

  await page.evaluate(() => {
    (window as unknown as TheaterModalsHarnessWindow).theaterModals?.initAdventureGuide(
      true,
      'adventure-keep',
    );
  });

  const modal = page.locator('#adventure-guide-modal');
  await expect(modal).toHaveClass(/active/, { timeout: 2000 });
  await expect(modal).toHaveAttribute('aria-hidden', 'false');

  await page.locator('#adventure-guide-ack-btn').click();
  await expect(modal).not.toHaveClass(/active/);
  await expect(modal).toHaveAttribute('aria-hidden', 'true');

  expect(
    await page.evaluate(() => ({
      globalSeen: localStorage.getItem('narratron_adventure_guide_seen'),
      theaterSeen: localStorage.getItem('narratron_adventure_guide_seen:adventure-keep'),
    })),
  ).toEqual({ globalSeen: 'true', theaterSeen: 'true' });

  // Calling initAdventureGuide again does not auto-open once seen
  await page.evaluate(() => {
    (window as unknown as TheaterModalsHarnessWindow).theaterModals?.initAdventureGuide(
      true,
      'adventure-keep',
    );
  });
  await page.waitForTimeout(80);
  await expect(modal).not.toHaveClass(/active/);

  // Reopening from pullout menu closes pullout and opens adventure modal; Escape closes it
  await page.locator('#menu-left-toggle-btn').click();
  await expect(page.locator('#pullout-overlay')).toHaveClass(/active/);
  await page.locator('#menu-item-adventure-guide').click();
  await expect(page.locator('#pullout-overlay')).not.toHaveClass(/active/);
  await expect(modal).toHaveClass(/active/);
  await page.keyboard.press('Escape');
  await expect(modal).not.toHaveClass(/active/);

  // Non-adventure mode hides the pullout menu item
  await page.evaluate(() => {
    (window as unknown as TheaterModalsHarnessWindow).theaterModals?.initAdventureGuide(
      false,
      'adventure-keep',
    );
  });
  await page.locator('#menu-left-toggle-btn').click();
  await expect(page.locator('#menu-item-adventure-guide')).toBeHidden();
});

test('viewer collab guide auto-opens when unseen and respects Escape priority', async ({
  canvas,
  page,
}) => {
  await mountModalsHarness(canvas, { theaterId: 'collab-stage' });

  const collabModal = page.locator('#viewer-collab-guide-modal');
  await page.evaluate(() => {
    (window as unknown as TheaterModalsHarnessWindow).theaterModals?.maybeAutoOpenViewerCollabGuide(
      'collab-stage',
      20,
    );
  });

  await expect(collabModal).toHaveClass(/active/, { timeout: 2000 });
  await expect(page.locator('#viewer-collab-status')).toContainText('Collaboration Mode is on');

  // Higher-priority orator command consumes Escape before viewer collab guide
  await page.evaluate(() => {
    (window as unknown as TheaterModalsHarnessWindow).oratorCommandOpen = true;
  });
  await page.keyboard.press('Escape');
  await expect(collabModal).toHaveClass(/active/);
  expect(
    await page.evaluate(() => (window as unknown as TheaterModalsHarnessWindow).actionLog),
  ).toContain('close-orator-command');

  // Next Escape closes the viewer collab guide and marks localStorage seen
  await page.keyboard.press('Escape');
  await expect(collabModal).not.toHaveClass(/active/);
  expect(
    await page.evaluate(() =>
      localStorage.getItem('narratron_viewer_collab_guide_seen:collab-stage'),
    ),
  ).toBe('true');

  // Re-running auto-open after seen is a no-op
  const scheduled = await page.evaluate(() =>
    (window as unknown as TheaterModalsHarnessWindow).theaterModals?.maybeAutoOpenViewerCollabGuide(
      'collab-stage',
      10,
    ),
  );
  expect(scheduled).toBe(false);
});

test('theater settings modal filters by chips, searches, updates single values, and handles errors', async ({
  canvas,
  page,
}) => {
  interface MockSetting {
    path: string;
    title: string;
    group: string;
    kind: 'toggle' | 'text' | 'multiline' | 'number' | 'choice';
    description: string;
    choices: string[];
    value: string | boolean | number | null;
  }

  let settingsState: MockSetting[] = [
    {
      path: 'live_agent.special_instructions',
      title: 'Agent instructions',
      group: 'Narration',
      kind: 'multiline',
      description: 'Tell the live agent how to narrate and interact with the audience.',
      choices: [],
      value: 'Be quirky and playful.',
    },
    {
      path: 'image_generation.enabled',
      title: 'AI image generation',
      group: 'Images',
      kind: 'toggle',
      description: 'Allow the agent to create new images.',
      choices: [],
      value: true,
    },
    {
      path: 'visuals.style',
      title: 'Visual style',
      group: 'Images',
      kind: 'text',
      description: 'Describe the look of generated images.',
      choices: [],
      value: 'charming',
    },
    {
      path: 'visuals.cycle_length',
      title: 'Image display time',
      group: 'Images',
      kind: 'number',
      description: 'Minimum time an image stays on the canvas, in seconds.',
      choices: [],
      value: 8,
    },
    {
      path: 'animation.forced_technique',
      title: 'Animation technique',
      group: 'Images',
      kind: 'choice',
      description: 'Choose a technique or let the agent select one for each scene.',
      choices: ['triframe', 'layered', 'video'],
      value: null,
    },
    {
      path: 'music.use_generated_music',
      title: 'Generated music',
      group: 'Audio',
      kind: 'toggle',
      description: 'Allow the agent to create or use AI generated music.',
      choices: [],
      value: false,
    },
  ];

  let getStatus = 200;
  let getErrorDetail = 'Only the theater owner can edit settings.';
  let patchError: { status: number; detail: string } | null = null;
  const pendingPatch: { release: (() => void) | null } = { release: null };
  let holdNextPatch = false;
  const patchPayloads: Array<{ path: string; value: unknown; previous_value: unknown }> = [];

  await canvas.serveRoute(
    (url) =>
      url.origin === CANVAS_ORIGIN &&
      url.pathname === '/api/theaters/stage-alpha/config/settings',
    async (route) => {
      if (route.request().method() === 'GET') {
        if (getStatus !== 200) {
          await route.fulfill({ status: getStatus, json: { detail: getErrorDetail } });
          return;
        }
        await route.fulfill({ status: 200, json: settingsState });
        return;
      }

      const payload = route.request().postDataJSON() as {
        path: string;
        value: string | boolean | number | null;
        previous_value: string | boolean | number | null;
      };
      patchPayloads.push(payload);

      if (holdNextPatch) {
        holdNextPatch = false;
        await new Promise<void>((resolve) => {
          pendingPatch.release = resolve;
        });
      }

      if (patchError) {
        const err = patchError;
        patchError = null;
        await route.fulfill({ status: err.status, json: { detail: err.detail } });
        return;
      }

      const target = settingsState.find((item) => item.path === payload.path);
      if (!target) {
        await route.fulfill({ status: 422, json: { detail: 'Unknown setting.' } });
        return;
      }
      target.value = payload.value;
      await route.fulfill({ status: 200, json: target });
    },
  );

  await mountModalsHarness(canvas, { theaterId: 'stage-alpha' });

  // Open via pullout menu
  await page.locator('#menu-left-toggle-btn').click();
  await page.locator('#menu-item-theater-config').click();

  const modal = page.locator('#theater-config-modal');
  const chips = page.locator('#theater-config-chips');
  const searchInput = page.locator('#theater-config-search');
  await expect(page.locator('#pullout-overlay')).not.toHaveClass(/active/);
  await expect(modal).toHaveClass(/active/);

  // Chips render All + unique groups in order
  await expect(chips.getByRole('button', { name: 'All' })).toHaveAttribute('aria-pressed', 'true');
  await expect(chips.getByRole('button', { name: 'Narration' })).toBeVisible();
  await expect(chips.getByRole('button', { name: 'Images' })).toBeVisible();
  await expect(chips.getByRole('button', { name: 'Audio' })).toBeVisible();

  const card = modal.locator('.theater-settings-modal-card');
  const allHeight = (await card.boundingBox())?.height ?? 0;
  expect(allHeight).toBeGreaterThan(300);

  // Filter by Audio chip and verify panel height stays consistent
  await chips.getByRole('button', { name: 'Audio' }).click();
  await expect(chips.getByRole('button', { name: 'Audio' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await expect(page.locator('.theater-setting-card')).toHaveCount(1);
  await expect(page.locator('.theater-setting-title')).toHaveText(['Generated music']);
  expect((await card.boundingBox())?.height).toBeCloseTo(allHeight, 0);

  // Search within selected chip shows scoped empty state with "Search All Sections"
  await searchInput.fill('visual style');
  await expect(page.locator('#theater-config-search-clear')).toBeVisible();
  await expect(page.getByText('No results in Audio')).toBeVisible();
  expect((await card.boundingBox())?.height).toBeCloseTo(allHeight, 0);
  await page.getByRole('button', { name: 'Search All Sections' }).click();
  await expect(chips.getByRole('button', { name: 'All' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('.theater-setting-card')).toHaveCount(1);
  await expect(page.locator('.theater-setting-title')).toHaveText(['Visual style']);

  // Clear search restores all settings
  await page.locator('#theater-config-search-clear').click();
  await expect(searchInput).toHaveValue('');
  await expect(page.locator('.theater-setting-card')).toHaveCount(6);

  // Clicking an active group chip toggles back to All
  await chips.getByRole('button', { name: 'Images' }).click();
  await expect(page.locator('.theater-setting-card')).toHaveCount(4);
  await chips.getByRole('button', { name: 'Images' }).click();
  await expect(chips.getByRole('button', { name: 'All' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.locator('.theater-setting-card')).toHaveCount(6);

  // Toggle setting updates immediately via single-setting PATCH
  const musicToggle = page.getByRole('switch', { name: 'Generated music' });
  await expect(musicToggle).not.toBeChecked();
  await musicToggle.click();
  await expect(musicToggle).toBeChecked();
  await expect(
    page.locator('.theater-setting-card[data-setting-path="music.use_generated_music"]'),
  ).toContainText('✓ Saved');
  expect(patchPayloads[0]).toEqual({
    path: 'music.use_generated_music',
    value: true,
    previous_value: false,
  });

  // Choice setting updates immediately (and supports Automatic -> null)
  const techniqueSelect = page.getByLabel('Animation technique selection');
  await expect(techniqueSelect).toHaveValue('');
  await techniqueSelect.selectOption('layered');
  await expect(techniqueSelect).toHaveValue('layered');
  await techniqueSelect.selectOption('');
  await expect(techniqueSelect).toHaveValue('');
  expect(patchPayloads[1]).toEqual({
    path: 'animation.forced_technique',
    value: 'layered',
    previous_value: null,
  });
  expect(patchPayloads[2]).toEqual({
    path: 'animation.forced_technique',
    value: null,
    previous_value: 'layered',
  });

  // Number setting validates invalid input client-side, then saves valid number
  const cycleInput = page.getByLabel('Image display time', { exact: true });
  const cycleSave = page.getByRole('button', { name: 'Save Image display time' });
  await expect(cycleSave).toBeDisabled();
  await cycleInput.fill('not-a-number');
  await expect(cycleSave).toBeEnabled();
  await cycleSave.click();
  await expect(
    page.locator('.theater-setting-card[data-setting-path="visuals.cycle_length"]'),
  ).toContainText('Enter a number.');
  expect(patchPayloads).toHaveLength(3);

  await cycleInput.fill('12');
  await cycleSave.click();
  await expect(cycleSave).toBeDisabled();
  await expect(
    page.locator('.theater-setting-card[data-setting-path="visuals.cycle_length"]'),
  ).toContainText('✓ Saved');
  expect(patchPayloads[3]).toEqual({
    path: 'visuals.cycle_length',
    value: 12,
    previous_value: 8,
  });

  // Text setting saves via Enter key and handles server error inline
  const styleInput = page.getByLabel('Visual style', { exact: true });
  patchError = { status: 409, detail: 'This setting changed. Reload settings and try again.' };
  await styleInput.fill('watercolor');
  await styleInput.press('Enter');
  await expect(
    page.locator('.theater-setting-card[data-setting-path="visuals.style"]'),
  ).toContainText('This setting changed. Reload settings and try again.');

  // Multiline setting saves via Save button
  const instructionsInput = page.getByLabel('Agent instructions', { exact: true });
  const instructionsSave = page.getByRole('button', { name: 'Save Agent instructions' });
  await instructionsInput.fill('Keep scenes atmospheric and calm.');
  await instructionsSave.click();
  await expect(instructionsSave).toBeDisabled();
  expect(patchPayloads[5]).toEqual({
    path: 'live_agent.special_instructions',
    value: 'Keep scenes atmospheric and calm.',
    previous_value: 'Be quirky and playful.',
  });

  // Pending save disables Done/Close/Reload and blocks Escape dismissal
  holdNextPatch = true;
  await page.getByRole('switch', { name: 'AI image generation' }).click();
  await expect(page.locator('#config-modal-done-btn')).toBeDisabled();
  await expect(page.locator('#config-modal-close-btn')).toBeDisabled();
  await expect(page.locator('#config-modal-reload-btn')).toBeDisabled();
  await page.keyboard.press('Escape');
  await expect(modal).toHaveClass(/active/);

  pendingPatch.release?.();
  await expect(page.locator('#config-modal-done-btn')).toBeEnabled();

  // Reload button re-fetches settings and clears saved badges
  await page.locator('#config-modal-reload-btn').click();
  await expect(
    page.locator('.theater-setting-card[data-setting-path="visuals.style"]'),
  ).not.toContainText('This setting changed.');

  // Close via Done, reopen with GET 403 error, retry after fixing status, close via Escape
  await page.locator('#config-modal-done-btn').click();
  await expect(modal).not.toHaveClass(/active/);

  getStatus = 403;
  await page.locator('#menu-left-toggle-btn').click();
  await page.locator('#menu-item-theater-config').click();
  await expect(page.getByText("Couldn't load settings")).toBeVisible();
  await expect(page.getByText('Only the theater owner can edit settings.')).toBeVisible();

  getStatus = 200;
  await page.getByRole('button', { name: 'Retry' }).click();
  await expect(page.locator('.theater-setting-card')).toHaveCount(6);

  await page.keyboard.press('Escape');
  await expect(modal).not.toHaveClass(/active/);

  // Destroy detaches listeners
  await page.evaluate(() => {
    (window as unknown as TheaterModalsHarnessWindow).theaterModals?.destroy();
  });
  await page.locator('#menu-left-toggle-btn').click();
  await expect(page.locator('#pullout-overlay')).not.toHaveClass(/active/);
});
