import fs from 'node:fs';
import path from 'node:path';
import { CANVAS_ORIGIN, expect, TEMPLATES_DIR, test } from '../testing/canvas_fixtures';

interface TopbarHarnessWindow extends Window {
  pricingCalls?: number;
}

function renderTopbarSnippet(showPricing = false): string {
  let html = fs.readFileSync(path.join(TEMPLATES_DIR, 'shared_topbar.html'), 'utf-8');
  html = html.replace(/\{% if active_page == 'join' %\}([\s\S]*?)\{% endif %\}/g, '');
  html = html.replace(/\{% if show_pricing %\}([\s\S]*?)\{% endif %\}/g, showPricing ? '$1' : '');
  html = html.replace(/\{%[^%]*%\}/g, '');
  return html;
}

test('the credit pill opens the purchase dialog on pages without a pricing button', async ({
  canvas,
  page,
}) => {
  await canvas.serveRoute(
    (url: URL) => url.origin === CANVAS_ORIGIN && url.pathname === '/api/auth/me',
    async (route) => {
      await route.fulfill({
        json: { authenticated: true, user: { username: 'Ada', credits: 12.5 } },
      });
    },
  );

  await canvas.mount({
    html: renderTopbarSnippet(),
    stylesheets: ['/static/css/auth-flow.css'],
    moduleScripts: ['import "/static/generated/shared/auth-flow.js";'],
  });

  const creditPill = page.getByRole('button', { name: /12\.5.*Buy/ });
  await creditPill.click();

  const dialog = page.getByRole('dialog', { name: /Buy Credits/ });
  await expect(dialog).toBeVisible();
  await expect(dialog.locator('#buyCreditsCurrentBalance')).toHaveText('Balance: 12.5 Cr');
  await expect(dialog.locator('[data-credit-rates]')).toBeHidden();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(creditPill).toBeFocused();
});

test('shared_topbar mobile menu toggles and closes via scrim, nav item, Escape, and desktop resize', async ({
  canvas,
  page,
}) => {
  const topbarHtml = renderTopbarSnippet(true);
  expect(topbarHtml).toContain('/static/generated/shared/shared-topbar.js');

  await canvas.serveRoute(
    (url: URL) => url.origin === CANVAS_ORIGIN && url.pathname === '/api/auth/me',
    async (route) => {
      await route.fulfill({ json: { authenticated: false } });
    },
  );

  await canvas.mount({
    viewport: { width: 420, height: 800 },
    html: topbarHtml,
    stylesheets: ['/static/css/auth-flow.css'],
    moduleScripts: [
      `
      window.pricingCalls = 0;
      window.openPricingModal = () => { window.pricingCalls += 1; };
      `,
    ],
  });

  const header = page.locator('header.narratron-topbar');
  const toggle = header.locator('.mobile-menu-toggle');
  const scrim = header.locator('.mobile-menu-scrim');

  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await expect(toggle).toHaveAttribute('aria-label', 'Open navigation menu');

  await toggle.click();
  await expect(header).toHaveClass(/mobile-menu-open/);
  await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  await expect(toggle).toHaveAttribute('aria-label', 'Close navigation menu');

  // Clicking the scrim closes the menu.
  await scrim.click({ force: true });
  await expect(header).not.toHaveClass(/mobile-menu-open/);
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');

  // Clicking a button inside .nav-links invokes its action and closes the menu.
  await toggle.click();
  await expect(header).toHaveClass(/mobile-menu-open/);
  await header.locator('.auth-nav-btn', { hasText: 'Log In' }).click();
  await expect(header).not.toHaveClass(/mobile-menu-open/);
  await expect(page.locator('#authModal')).toHaveClass(/active/);
  await page.keyboard.press('Escape');

  // Pressing Escape closes the menu.
  await toggle.click();
  await expect(header).toHaveClass(/mobile-menu-open/);
  await page.keyboard.press('Escape');
  await expect(header).not.toHaveClass(/mobile-menu-open/);

  // Resizing to desktop (>= 761px) closes the menu automatically.
  await toggle.click();
  await expect(header).toHaveClass(/mobile-menu-open/);
  await page.setViewportSize({ width: 900, height: 800 });
  await expect(header).not.toHaveClass(/mobile-menu-open/);

  // Pricing button triggers openPricingModal.
  await header.getByRole('button', { name: /Pricing/ }).click();
  expect(
    await page.evaluate(() => (window as unknown as TopbarHarnessWindow).pricingCalls),
  ).toBe(1);
});
