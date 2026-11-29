import { expect, test, type Page } from '@playwright/test';
import { readFile } from 'node:fs/promises';

const STORAGE_KEY = 'ai-conference-workspace-v1';

async function fresh(page: Page) {
  await page.goto('/');
  await page.evaluate(() => {
    localStorage.clear();
    localStorage.removeItem('ai-conference-theme');
  });
  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();
}

async function openSeedProject(page: Page) {
  await page.locator('.project-card').first().click();
  await expect(page.getByRole('heading', { level: 1, name: 'Research overview' })).toBeVisible();
}

test('damaged nested saved state shows recovery controls and can be reset safely', async ({ page }) => {
  await fresh(page);

  // Keep the top-level schema valid but damage a nested run field so the
  // project-level validator, rather than JSON.parse(), has to catch it.
  await page.evaluate((key) => {
    const state = JSON.parse(localStorage.getItem(key) ?? '{}');
    state.projects[0].run.status = 'DefinitelyNotAStatus';
    localStorage.setItem(key, JSON.stringify(state));
  }, STORAGE_KEY);

  await page.reload();
  const alert = page.getByRole('alert');
  await expect(alert).toBeVisible();
  await expect(alert).toContainText('Unsupported or damaged saved workspace');
  await expect(alert.getByRole('button', { name: 'Open recovery settings' })).toBeVisible();

  // The app falls back to its recoverable shell rather than the error boundary.
  await expect(page.locator('.fatal-error')).toHaveCount(0);
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();

  await alert.getByRole('button', { name: 'Open recovery settings' }).click();
  const settings = page.getByRole('dialog', { name: 'Workspace settings & data' });
  await expect(settings).toBeVisible();
  await expect(settings).toContainText('Local-first demo');
  const rawDownloadPromise = page.waitForEvent('download');
  await settings.getByRole('button', { name: 'Download original saved data' }).click();
  const rawDownload = await rawDownloadPromise;
  expect(rawDownload.suggestedFilename()).toBe('workspace-recovery-raw.txt');
  const original = JSON.parse(await readFile((await rawDownload.path())!, 'utf8'));
  expect(original.projects[0].run.status).toBe('DefinitelyNotAStatus');

  await settings.getByText('Recovery · reset local demo').click();
  await settings.getByRole('button', { name: 'Confirm reset local demo data' }).click();

  await expect(settings).toHaveCount(0);
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.locator('.fatal-error')).toHaveCount(0);
  await expect(page.locator('.project-card')).toHaveCount(1);
  await expect(page.getByText('Local demo reset. Live research data unchanged.')).toBeVisible();

  // The reset writes a fresh, valid workspace that survives another reload.
  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(page.locator('.project-card')).toHaveCount(1);
});

test('Escape closes a modal and focus returns to the triggering control', async ({ page }) => {
  await fresh(page);

  const trigger = page.getByRole('button', { name: 'New Project' });
  await trigger.click();
  const dialog = page.getByRole('dialog', { name: 'Start a new research project' });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole('button', { name: 'Close dialog' })).toBeFocused();
  await page.keyboard.press('Shift+Tab');
  await expect(dialog.getByRole('button', { name: 'Cancel', exact: true })).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(dialog.getByRole('button', { name: 'Close dialog' })).toBeFocused();

  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(trigger).toBeFocused();

  // A second open/close cycle confirms focus is restored each time.
  await trigger.click();
  await expect(page.getByRole('dialog', { name: 'Start a new research project' })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog', { name: 'Start a new research project' })).toHaveCount(0);
  await expect(trigger).toBeFocused();
});

test('paper PDF download is a real PDF and LaTeX source downloads as .tex', async ({ page }) => {
  await fresh(page);
  await openSeedProject(page);
  await page
    .getByRole('navigation', { name: 'Research workflow' })
    .getByRole('button', { name: /^Auto Paper Draft/ })
    .click();
  await expect(page.getByRole('heading', { level: 1, name: 'Auto Paper Draft' })).toBeVisible();

  const pdfDownloadPromise = page.waitForEvent('download');
  await page.locator('.paper-toolbar .button-group').getByRole('button', { name: 'PDF', exact: true }).click();
  const pdfDownload = await pdfDownloadPromise;
  expect(pdfDownload.suggestedFilename()).toBe('demo-paper-v1.pdf');
  const pdfPath = await pdfDownload.path();
  expect(pdfPath).toBeTruthy();
  const pdfBytes = await readFile(pdfPath!);
  expect(pdfBytes.length).toBeGreaterThan(1_000);
  expect(pdfBytes.subarray(0, 4).toString('ascii')).toBe('%PDF');

  await page.locator('.paper-toolbar .tabs').getByRole('button', { name: 'LaTeX' }).click();
  await expect(page.locator('.latex-source')).toContainText('\\documentclass{article}');

  const texDownloadPromise = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Download LaTeX source' }).click();
  const texDownload = await texDownloadPromise;
  expect(texDownload.suggestedFilename()).toBe('demo-paper-v1.tex');
  const texPath = await texDownload.path();
  expect(texPath).toBeTruthy();
  const tex = await readFile(texPath!, 'utf8');
  expect(tex).toContain('% DEMO ONLY');
  expect(tex).toContain('\\documentclass{article}');
  expect(tex).toContain('\\section{Abstract}');
});

test('mobile activity panel opens and closes from the project header', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await fresh(page);
  await openSeedProject(page);

  const showButton = page.getByRole('button', { name: 'Show agent activity' });
  const panel = page.locator('aside.activity-panel');
  await expect(showButton).toBeVisible();
  await expect(panel).toHaveCount(0);

  await showButton.click();
  await expect(panel).toBeVisible();
  await expect(panel.getByRole('heading', { name: 'Research activity' })).toBeVisible();
  const openedBox = await panel.boundingBox();
  expect(openedBox).not.toBeNull();
  expect(openedBox!.x).toBeGreaterThanOrEqual(0);
  expect(openedBox!.width).toBeLessThanOrEqual(390);
  await expect(panel.getByRole('button', { name: 'Close activity panel' })).toBeVisible();

  await panel.getByRole('button', { name: 'Close activity panel' }).click();
  await expect(panel).toHaveCount(0);
  await expect(showButton).toBeVisible();

  // Reopen to prove the header control toggles the panel repeatedly.
  await showButton.click();
  await expect(panel).toBeVisible();
  await expect(page.getByRole('button', { name: 'Hide agent activity' })).toBeVisible();
});
