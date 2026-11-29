import { expect, test, type Page } from '@playwright/test';

async function fresh(page: Page) {
  await page.goto('/');
  await page.evaluate(() => {
    localStorage.clear();
    localStorage.removeItem('ai-conference-theme');
  });
  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();
}

test('dark theme persists and the small-screen workflow navigation opens without overflow', async ({ page }) => {
  await fresh(page);
  const html = page.locator('html');
  await expect(html).toHaveAttribute('data-theme', 'light');

  await page.getByRole('button', { name: 'Toggle dark mode' }).click();
  await expect(html).toHaveAttribute('data-theme', 'dark');
  await expect.poll(() => page.evaluate(() => localStorage.getItem('ai-conference-theme'))).toBe('dark');

  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();
  await expect(html).toHaveAttribute('data-theme', 'dark');

  await page.setViewportSize({ width: 390, height: 844 });
  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();

  // No horizontal page overflow at a phone-sized viewport.
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
  await expect(page.locator('.project-grid:not(.real-grid)')).toHaveCount(1);
  const columns = await page.locator('.project-grid:not(.real-grid)').evaluate((element) => getComputedStyle(element).gridTemplateColumns);
  expect(columns.split(' ')).toHaveLength(1);

  // The desktop sidebar starts off-canvas and the menu button reveals it.
  const sidebar = page.locator('.left-sidebar');
  await expect(sidebar).not.toHaveClass(/mobile-open/);
  const before = await sidebar.boundingBox();
  expect(before?.x ?? 0).toBeLessThan(0);

  await page.getByRole('button', { name: 'Open workflow navigation' }).click();
  await expect(sidebar).toHaveClass(/mobile-open/);
  await expect.poll(async () => (await sidebar.boundingBox())?.x ?? -1).toBeGreaterThanOrEqual(0);
  await expect(
    page.getByRole('navigation', { name: 'Research workflow' }).getByRole('button', { name: /Overview/ }),
  ).toBeVisible();

  // Still dark after resizing and interacting.
  await expect(html).toHaveAttribute('data-theme', 'dark');
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
});
