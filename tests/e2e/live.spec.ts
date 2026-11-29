import { expect, test, type Page } from '@playwright/test';

async function fresh(page: Page) {
  await page.goto('/');
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();
}

async function enterLive(page: Page) {
  await page.locator('.mode-switch').getByRole('button', { name: 'Live · read only' }).click();
}

test('live catalog shows loading, read-only data and verified artifact links', async ({ page }) => {
  await fresh(page);
  const catalog = await (await page.request.get('/api/live/catalog')).json();
  test.skip(!catalog.projects?.length, 'No real projects configured on this host');
  const [first, second] = catalog.projects;

  const apiMethods: string[] = [];
  page.on('request', (request) => {
    if (request.url().includes('/api/')) apiMethods.push(request.method());
  });

  let catalogRequests = 0;
  await page.route('**/api/live/catalog', async (route) => {
    catalogRequests += 1;
    await new Promise((resolve) => setTimeout(resolve, 900));
    await route.continue();
  });

  await enterLive(page);
  await expect(page.getByRole('status')).toContainText('Reading project registry, APD jobs and APR evidence');
  await expect(page.locator('.live-project-tabs button')).toHaveCount(catalog.projects.length);

  await expect(page.getByText('LIVE DATA · READ ONLY')).toBeVisible();
  await expect(page.locator('.live-project-tabs button').first()).toHaveText(first.name);
  await expect(page.getByRole('heading', { level: 2 })).toContainText(first.title);

  // The live view exposes no demo mutation or execution controls.
  await expect(
    page.getByRole('button', { name: /Start experiment|Complete next demo step|Approve|Pause|Stop|Retry/ }),
  ).toHaveCount(0);

  const artifactLinks = await page.locator('main a[href*="/api/"]').evaluateAll((links) =>
    links.map((link) => link.getAttribute('href') ?? ''),
  );
  expect(artifactLinks.length).toBeGreaterThan(0);
  expect(artifactLinks.every((href) => href.startsWith('/api/live/artifacts/'))).toBe(true);
  expect(artifactLinks.some((href) => href.startsWith('/api/artifacts/'))).toBe(false);

  if (second) {
    await page.locator('.live-project-tabs button').filter({ hasText: second.name }).click();
    await expect(page.getByRole('heading', { level: 2 })).toContainText(second.title);
  }

  await page.getByRole('button', { name: 'Refresh sources' }).click();
  await expect.poll(() => catalogRequests).toBeGreaterThanOrEqual(2);
  await expect(page.getByText('LIVE DATA · READ ONLY')).toBeVisible();
  expect(apiMethods.length).toBeGreaterThan(0);
  expect(apiMethods.every((method) => method === 'GET')).toBe(true);
});

test('live gateway failure is recoverable without leaving read-only mode', async ({ page }) => {
  await fresh(page);
  const catalog = await (await page.request.get('/api/live/catalog')).json();

  const apiMethods: string[] = [];
  page.on('request', (request) => {
    if (request.url().includes('/api/')) apiMethods.push(request.method());
  });

  let failCatalog = true;
  await page.route('**/api/live/catalog', async (route) => {
    if (failCatalog) {
      await route.fulfill({ status: 503, contentType: 'application/json', body: '{}' });
      return;
    }
    await route.continue();
  });

  await enterLive(page);
  await expect(page.getByRole('heading', { name: 'Research source unavailable' })).toBeVisible();
  await expect(page.locator('main')).toContainText('Read-only gateway returned 503');
  await expect(page.getByRole('button', { name: 'Retry read-only gateway' })).toBeVisible();
  await expect(page.getByText('LIVE · READ ONLY', { exact: true })).toBeVisible();
  await expect(
    page.getByRole('button', { name: /Start experiment|Complete next demo step|Approve|Pause|Stop/ }),
  ).toHaveCount(0);

  failCatalog = false;
  await page.getByRole('button', { name: 'Retry read-only gateway' }).click();
  await expect(page.locator('.live-project-tabs button')).toHaveCount(catalog.projects.length);
  await expect(page.getByRole('heading', { name: 'Research source unavailable' })).toHaveCount(0);
  if (catalog.projects.length) await expect(page.locator('.live-project-tabs button').first()).toHaveText(catalog.projects[0].name);

  // Demo mode remains available and untouched after a gateway failure.
  await page.locator('.mode-switch').getByRole('button', { name: 'Demo' }).click();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();

  expect(apiMethods.length).toBeGreaterThanOrEqual(2);
  expect(apiMethods.every((method) => method === 'GET')).toBe(true);
});
