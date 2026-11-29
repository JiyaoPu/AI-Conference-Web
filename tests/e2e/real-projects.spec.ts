import { expect, test, type Page } from '@playwright/test';

// Verifies that the real projects shown in the UI agree exactly with the
// read-only gateway records, and that real artifacts are actually served.
type Catalog = { projects: Array<{ id: string; name: string; title: string; versionCount: number; reviews: Array<{ id: string; report?: { url: string } }>; versions: Array<{ id: string; date: string; pdf?: { url: string } | null; latex?: unknown[] }>; real: { stats: Record<string, number>; tables: Array<{ name: string }> } }> };

async function catalog(page: Page): Promise<Catalog | null> {
  const response = await page.request.get('/api/live/catalog');
  return response.ok() ? response.json() : null;
}

test('real projects match the gateway records and expose real artifacts', async ({ page }) => {
  await page.goto('/');
  const data = await catalog(page);
  test.skip(!data, 'Real records are not served on this host (protected or Demo-only).');
  const methods: string[] = [];
  page.on('request', r => { if (r.url().includes('/api/')) methods.push(r.method()); });
  const errors: string[] = [];
  page.on('pageerror', e => errors.push(e.message));

  await page.reload();
  await expect(page.locator('.real-project-card')).toHaveCount(data!.projects.length);
  for (const p of data!.projects) {
    const card = page.getByRole('button', { name: `Open real project ${p.name}` });
    await expect(card).toContainText(p.title);
    await expect(card.locator('.project-metrics')).toContainText(String(p.versionCount));
    await expect(card.locator('.project-metrics')).toContainText(String(p.reviews.length));
    await card.click();
    await expect(page.getByText('Real research records · read only.')).toBeVisible();
    await expect(page.locator('.stats-grid').first()).toContainText(String(p.real.stats.versions));
    await expect(page.locator('.stats-grid').first()).toContainText(String(p.real.stats.reviews));
    // No demo execution controls exist on real projects.
    await expect(page.getByRole('button', { name: /Start experiment|Complete next demo step|Approve|Run demo review|Pause|Stop/ })).toHaveCount(0);

    const nav = (name: RegExp) => page.getByRole('navigation', { name: 'Research workflow' }).getByRole('button', { name }).click();
    await nav(/^Experiments/);
    await expect(page.locator('.results-list button')).toHaveCount(p.real.tables.length);
    await expect(page.locator('.table-viewer table')).toBeVisible();
    await nav(/^Auto Paper Draft/);
    await expect(page.locator('.version-scroll > button')).toHaveCount(p.versionCount);
    await nav(/^Auto Paper Review/);
    await expect(page.locator('.version-scroll > button')).toHaveCount(p.reviews.length);
    await expect(page.locator('.markdown-body').first()).toBeVisible();
    await page.getByRole('button', { name: 'AI Conference home' }).click();

    const pdf = p.versions.slice().sort((a, b) => a.date.localeCompare(b.date)).reverse().find(v => v.pdf);
    if (pdf) {
      const response = await page.request.get(pdf.pdf!.url);
      expect(response.headers()['content-type']).toContain('application/pdf');
      expect((await response.body()).subarray(0, 4).toString()).toBe('%PDF');
    }
    const withLatex = p.versions.find(v => v.latex?.length);
    if (withLatex) {
      const listing = await (await page.request.get(`/api/live/latex/${p.id}/${withLatex.id}`)).json();
      const file = listing.sets[0].files[0];
      const source = await page.request.get(file.url);
      expect(source.ok()).toBe(true);
      expect((await source.body()).length).toBe(file.size);
    }
  }
  expect(errors).toEqual([]);
  expect(methods.every(m => m === 'GET')).toBe(true);
});
