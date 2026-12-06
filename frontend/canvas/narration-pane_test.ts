import { expect, test } from '../testing/canvas_fixtures';

type NarrationPaneModule = typeof import('/static/generated/canvas/narration-pane.js');

const NARRATION_PANE_MODULE_URL = '/static/generated/canvas/narration-pane.js';

test('narration-pane toggles interactive reading state', async ({
  canvas,
  page,
}) => {
  await canvas.mount({
    stylesheets: ['/static/css/narration-pane.css'],
    html: '<div id="stage" style="position:relative;width:640px;height:360px;"><div id="narration-pane-mount"></div></div>',
  });

  const result = await page.evaluate(
    async ({ moduleUrl }) => {
      const mod = await window.__importModule<NarrationPaneModule>(moduleUrl);

      const mount = document.getElementById('narration-pane-mount');
      const pane = await mod.createNarrationPane(mount);

      // Replacing mount removes the placeholder and inserts #scene-dialogue-overlay.
      const mountStillPresent = document.getElementById('narration-pane-mount') !== null;
      const overlayId = pane.element.id;
      const overlayAriaLive = pane.element.getAttribute('aria-live');

      // Null/undefined prepare calls are safe no-ops.
      pane.prepare(null);
      pane.prepare(undefined);

      const caption = document.createElement('div');
      caption.className = 'scene-description';
      caption.textContent = Array.from(
        { length: 20 },
        (_, index) => `Line ${index + 1}: Mist drifts across the stone courtyard.`,
      ).join(' ');
      pane.element.appendChild(caption);

      // Default state treats drawing color as selected (non-interactive overlay).
      pane.prepare(caption);
      const initialInteractive = pane.element.classList.contains('narration-interactive');
      const initialRole = caption.getAttribute('role');
      const initialAriaLabel = caption.getAttribute('aria-label');
      const initialTabIndex = caption.tabIndex;
      const initialTitle = caption.title;

      // Deselecting drawing color enables interactive scrolling and updates existing caption.
      pane.setDrawingColorSelected(false);
      const interactiveAfterDeselect = pane.element.classList.contains('narration-interactive');
      const tabIndexAfterDeselect = caption.tabIndex;
      const titleAfterDeselect = caption.title;

      // Subsequent prepare() calls inherit the current deselected state.
      const nextCaption = document.createElement('div');
      nextCaption.className = 'scene-description';
      nextCaption.textContent = 'A new scene begins.';
      pane.prepare(nextCaption);
      const nextTabIndexWhileDeselected = nextCaption.tabIndex;

      // Re-selecting drawing color disables interactive scrolling again.
      pane.setDrawingColorSelected(true);
      const interactiveAfterReselect = pane.element.classList.contains('narration-interactive');
      const tabIndexAfterReselect = caption.tabIndex;
      const titleAfterReselect = caption.title;

      return {
        mountStillPresent,
        overlayId,
        overlayAriaLive,
        initialInteractive,
        initialRole,
        initialAriaLabel,
        initialTabIndex,
        initialTitle,
        interactiveAfterDeselect,
        tabIndexAfterDeselect,
        titleAfterDeselect,
        nextTabIndexWhileDeselected,
        interactiveAfterReselect,
        tabIndexAfterReselect,
        titleAfterReselect,
      };
    },
    { moduleUrl: NARRATION_PANE_MODULE_URL },
  );

  expect(result).toEqual({
    mountStillPresent: false,
    overlayId: 'scene-dialogue-overlay',
    overlayAriaLive: 'polite',
    initialInteractive: false,
    initialRole: 'region',
    initialAriaLabel: 'Scene narration',
    initialTabIndex: -1,
    initialTitle: 'Deselect the active drawing color to scroll the full narration',
    interactiveAfterDeselect: true,
    tabIndexAfterDeselect: 0,
    titleAfterDeselect: 'Scroll to read the full narration',
    nextTabIndexWhileDeselected: 0,
    interactiveAfterReselect: false,
    tabIndexAfterReselect: -1,
    titleAfterReselect: 'Deselect the active drawing color to scroll the full narration',
  });
});

test('createNarrationPane enforces mount, fetch status, and non-empty template errors', async ({
  canvas,
  page,
}) => {
  await canvas.mount({
    html: '<div id="mount-a"></div><div id="mount-b"></div>',
  });

  const missingMountError = await page.evaluate(async (moduleUrl: string) => {
    const { createNarrationPane } = await window.__importModule<NarrationPaneModule>(moduleUrl);
    try {
      await createNarrationPane(null);
      return null;
    } catch (error) {
      return error instanceof Error ? error.message : String(error);
    }
  }, NARRATION_PANE_MODULE_URL);
  expect(missingMountError).toBe('Narration pane mount point is missing.');

  await canvas.serveRoute(
    (url: URL) => url.pathname === '/static/html/narration-pane.html',
    async (route) => {
      await route.fulfill({ status: 500, body: 'Server error' });
    },
  );
  const fetchError = await page.evaluate(async (moduleUrl: string) => {
    const { createNarrationPane } = await window.__importModule<NarrationPaneModule>(moduleUrl);
    try {
      await createNarrationPane(document.getElementById('mount-a'));
      return null;
    } catch (error) {
      return error instanceof Error ? error.message : String(error);
    }
  }, NARRATION_PANE_MODULE_URL);
  expect(fetchError).toBe('Unable to load narration pane (500).');

  await canvas.serveRoute(
    (url: URL) => url.pathname === '/static/html/narration-pane.html',
    async (route) => {
      await route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: '   ' });
    },
  );
  const emptyTemplateError = await page.evaluate(async (moduleUrl: string) => {
    const { createNarrationPane } = await window.__importModule<NarrationPaneModule>(moduleUrl);
    try {
      await createNarrationPane(document.getElementById('mount-b'));
      return null;
    } catch (error) {
      return error instanceof Error ? error.message : String(error);
    }
  }, NARRATION_PANE_MODULE_URL);
  expect(emptyTemplateError).toBe('Narration pane template is empty.');
});

test('narration-pane cleanly fits 5 lines without clipping and expands longer text on hover', async ({
  canvas,
  page,
}) => {
  await page.setViewportSize({ width: 1400, height: 900 });
  await canvas.mount({
    stylesheets: ['/static/css/narration-pane.css'],
    html: '<div id="stage" style="position:relative;width:100%;height:100vh;"><div id="narration-pane-mount"></div></div>',
  });

  const fiveLineMetrics = await page.evaluate(async (moduleUrl: string) => {
    const { createNarrationPane } = await window.__importModule<NarrationPaneModule>(moduleUrl);
    const pane = await createNarrationPane(document.getElementById('narration-pane-mount'));
    pane.setDrawingColorSelected(false);

    const caption = document.createElement('div');
    caption.className = 'scene-description';
    // Five explicit lines via <br> to verify the 5th line is never clipped.
    caption.innerHTML = [
      'Line 1: Mist drifts across the stone courtyard.',
      'Line 2: Lanterns sway above the arched doorway.',
      'Line 3: Footsteps echo along the wet flagstones.',
      'Line 4: A distant bell tolls through the fog.',
      'Line 5: The iron gate slowly swings ajar.',
    ].join('<br>');
    pane.element.appendChild(caption);
    pane.prepare(caption);

    const cs = getComputedStyle(caption);
    const rect = caption.getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(caption);
    const lineRects = Array.from(range.getClientRects()).filter((r) => r.width > 0 && r.height > 0);
    const fifthLineBottom = Math.max(...lineRects.map((r) => r.bottom));

    return {
      lineCount: lineRects.length,
      clientHeight: caption.clientHeight,
      scrollHeight: caption.scrollHeight,
      boxBottom: rect.bottom,
      paddingBottom: parseFloat(cs.paddingBottom),
      fifthLineBottom,
    };
  }, NARRATION_PANE_MODULE_URL);

  expect(fiveLineMetrics.lineCount).toBe(5);
  expect(fiveLineMetrics.scrollHeight).toBeLessThanOrEqual(fiveLineMetrics.clientHeight);
  // The 5th line's bottom must sit cleanly inside the content box (above bottom padding).
  expect(fiveLineMetrics.fifthLineBottom).toBeLessThanOrEqual(
    fiveLineMetrics.boxBottom - fiveLineMetrics.paddingBottom + 1,
  );

  // Now render 8 lines: collapsed height stays capped at 5 lines, hover expands & scrolls.
  const eightLineCollapsed = await page.evaluate(() => {
    const caption = document.querySelector<HTMLElement>('.scene-description')!;
    caption.innerHTML = Array.from(
      { length: 8 },
      (_, i) => `Line ${i + 1}: The corridor stretches deeper into shadow.`,
    ).join('<br>');
    return {
      clientHeight: caption.clientHeight,
      scrollHeight: caption.scrollHeight,
      lineClamp: getComputedStyle(caption).webkitLineClamp,
    };
  });

  expect(eightLineCollapsed.lineClamp).toBe('5');
  expect(eightLineCollapsed.scrollHeight).toBeGreaterThan(eightLineCollapsed.clientHeight);

  const captionLocator = page.locator('.scene-description');
  await captionLocator.hover();
  await expect(captionLocator).toHaveCSS('overflow-y', 'auto');
  const expandedHeight = await captionLocator.evaluate((el) => el.clientHeight);
  expect(expandedHeight).toBeGreaterThan(eightLineCollapsed.clientHeight);
});

test('narration-pane applies smoothly feathered dark backdrop without blur only when populated', async ({
  canvas,
  page,
}) => {
  await canvas.mount({
    stylesheets: ['/static/css/narration-pane.css'],
    html: '<div id="stage" style="position:relative;width:640px;height:360px;"><div id="narration-pane-mount"></div></div>',
  });

  const styles = await page.evaluate(async (moduleUrl: string) => {
    const { createNarrationPane } = await window.__importModule<NarrationPaneModule>(moduleUrl);
    const pane = await createNarrationPane(document.getElementById('narration-pane-mount'));
    const readBackdrop = () => {
      const overlayCs = getComputedStyle(pane.element);
      const beforeCs = getComputedStyle(pane.element, '::before');
      return {
        overlayBackdropFilter: overlayCs.backdropFilter,
        beforeContent: beforeCs.content,
        beforeBackgroundColor: beforeCs.backgroundColor,
        beforeBackdropFilter: beforeCs.backdropFilter,
        beforeMaskImage: beforeCs.maskImage || beforeCs.webkitMaskImage,
        beforeMaskComposite: beforeCs.maskComposite || beforeCs.webkitMaskComposite,
      };
    };

    const emptyInitial = readBackdrop();

    const caption = document.createElement('div');
    caption.className = 'scene-description';
    caption.textContent = 'Rain patters against the lantern glass.';
    pane.element.appendChild(caption);
    const withNarration = readBackdrop();

    pane.element.replaceChildren();
    const bubble = document.createElement('div');
    bubble.className = 'scene-dialogue-bubble speech';
    bubble.textContent = 'Watch the shadows near the pier.';
    pane.element.appendChild(bubble);
    const withDialogue = readBackdrop();

    pane.element.replaceChildren();
    const emptyCleared = readBackdrop();

    return {
      emptyInitial,
      withNarration,
      withDialogue,
      emptyCleared,
    };
  }, NARRATION_PANE_MODULE_URL);

  expect(styles.emptyInitial.overlayBackdropFilter).toBe('none');
  expect(styles.emptyInitial.beforeContent).toBe('none');

  expect(styles.withNarration.overlayBackdropFilter).toBe('none');
  expect(styles.withNarration.beforeContent).toBe('""');
  expect(styles.withNarration.beforeBackgroundColor).toBe('rgba(10, 15, 28, 0.76)');
  expect(styles.withNarration.beforeBackdropFilter).toBe('none');
  expect(styles.withNarration.beforeMaskImage).toContain('linear-gradient');
  expect(styles.withNarration.beforeMaskComposite).toMatch(/intersect|source-in/);

  expect(styles.withDialogue.overlayBackdropFilter).toBe('none');
  expect(styles.withDialogue.beforeContent).toBe('""');
  expect(styles.withDialogue.beforeBackgroundColor).toBe('rgba(10, 15, 28, 0.76)');
  expect(styles.withDialogue.beforeBackdropFilter).toBe('none');
  expect(styles.withDialogue.beforeMaskImage).toContain('linear-gradient');
  expect(styles.withDialogue.beforeMaskComposite).toMatch(/intersect|source-in/);

  expect(styles.emptyCleared.overlayBackdropFilter).toBe('none');
  expect(styles.emptyCleared.beforeContent).toBe('none');
});
