import { expect, test, type Page } from '@playwright/test';

const STORAGE_KEY = 'ai-conference-workspace-v1';

async function fresh(page: Page) {
  await page.goto('/');
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();
}

async function createPaper(page: Page) {
  await page.getByRole('button', { name: 'New Project' }).click();
  await page.getByRole('button', { name: 'Use the Agentic Edge Intelligence example' }).click();
  await page.getByRole('button', { name: 'Start research' }).click();
  await page.getByRole('button', { name: 'Approve proposal & continue' }).click();
  await page.getByRole('button', { name: 'Start experiment demo' }).click();

  for (let completed = 0; completed < 10; completed += 1) {
    await page.getByRole('button', { name: 'Complete next demo step' }).click();
    await expect.poll(() =>
      page.evaluate((key) => {
        const state = JSON.parse(localStorage.getItem(key) ?? '{}');
        return state.projects[0].experiments.filter((run: { status: string }) => run.status === 'Completed').length;
      }, STORAGE_KEY),
    ).toBe(completed + 1);
  }

  await page.getByRole('button', { name: 'Generate demo draft' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Auto Paper Draft' })).toBeVisible();
  await expect(page.getByLabel('Paper version')).toHaveValue('1');
}

async function paperState(page: Page) {
  return page.evaluate((key) => {
    const state = JSON.parse(localStorage.getItem(key) ?? '{}');
    return state.projects[0];
  }, STORAGE_KEY);
}

test('manual tracked revision creates a new version and restore never overwrites history', async ({ page }) => {
  await fresh(page);
  await createPaper(page);

  const abstract = page.locator('.paper-document section[data-section="Abstract"] p');
  const originalAbstract = (await abstract.innerText()).trim();
  expect(originalAbstract.length).toBeGreaterThan(50);

  await page.getByRole('button', { name: 'Rewrite' }).click();
  const editDialog = page.getByRole('dialog', { name: 'Rewrite · tracked manual revision' });
  await expect(editDialog).toBeVisible();
  const after = editDialog.locator('textarea.diff-after');
  await expect(after).toHaveValue(originalAbstract);
  await expect(editDialog.getByRole('button', { name: 'Accept as new version' })).toBeDisabled();

  const revisedAbstract = `${originalAbstract} E2E manual revision accepted as a new manuscript version.`;
  await after.fill(revisedAbstract);
  await editDialog.getByRole('button', { name: 'Accept as new version' }).click();

  await expect(page.getByLabel('Paper version')).toHaveValue('2');
  await expect(abstract).toContainText('E2E manual revision accepted');
  await expect(page.locator('.version-list > div')).toHaveCount(2);
  const versionTwo = page.locator('.version-list > div').filter({ hasText: 'Paper v2' });
  await expect(versionTwo).toContainText('Rewrite: Abstract · based on v1');

  // Compare v1 and v2 without changing either manuscript.
  await page.getByRole('button', { name: 'Compare versions' }).click();
  const compareDialog = page.getByRole('dialog', { name: 'Compare manuscript versions' });
  await expect(compareDialog).toBeVisible();
  await expect(compareDialog.locator('summary', { hasText: 'Abstract · Changed' })).toBeVisible();
  await expect(compareDialog.getByText('E2E manual revision accepted')).toBeVisible();
  await compareDialog.getByRole('button', { name: 'Close dialog' }).click();

  // Restoring v1 appends v3 and keeps v1/v2 intact.
  const versionOne = page.locator('.version-list > div').filter({ hasText: 'Paper v1' });
  await versionOne.getByRole('button', { name: 'Restore' }).click();
  await expect(page.getByLabel('Paper version')).toHaveValue('3');
  await expect(abstract).toContainText(originalAbstract.slice(0, 60));
  await expect(abstract).not.toContainText('E2E manual revision accepted');

  await expect(page.locator('.version-list > div')).toHaveCount(3);
  const versionThree = page.locator('.version-list > div').filter({ hasText: 'Paper v3' });
  await expect(versionThree).toContainText('Restored from Paper v1');

  const project = await paperState(page);
  expect(project.papers.map((paper: { id: number }) => paper.id)).toEqual([1, 2, 3]);
  expect(project.papers[0].change).toBe('Initial draft from ten demo experiments');
  expect(project.papers[1].change).toBe('Rewrite: Abstract · based on v1');
  expect(project.papers[2].change).toBe('Restored from Paper v1');
  expect(project.papers[0].sections.Abstract).toBe(originalAbstract);
  expect(project.papers[1].sections.Abstract).toContain('E2E manual revision accepted');
});
