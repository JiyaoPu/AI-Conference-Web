import { expect, test, type Page } from '@playwright/test';

const STORAGE_KEY = 'ai-conference-workspace-v1';
const TITLE = 'E2E pause resume cancel retention';

async function fresh(page: Page) {
  await page.goto('/');
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();
}

async function openOwnedProject(page: Page) {
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();
  await page.locator('.project-card').filter({ hasText: TITLE }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Research overview' })).toBeVisible();
}

async function goToExperiments(page: Page) {
  await page.getByRole('navigation', { name: 'Research workflow' }).getByRole('button', { name: /^Experiments/ }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Experiments' })).toBeVisible();
}

async function projectState(page: Page) {
  return page.evaluate(
    ({ key, title }) => {
      const state = JSON.parse(localStorage.getItem(key) ?? '{}');
      return state.projects.find((project: { title: string }) => project.title === title);
    },
    { key: STORAGE_KEY, title: TITLE },
  );
}

test('pause, resume, cancel and localStorage persistence preserve completed artifacts', async ({ page }) => {
  await fresh(page);

  await page.getByRole('button', { name: 'New Project' }).click();
  await page.getByLabel(/Research title/).fill(TITLE);
  await page
    .getByLabel(/Research objective/)
    .fill('Exercise pause, resume, cancellation and persistence with local demo data only.');
  await page.getByRole('button', { name: 'Start research' }).click();
  await page.getByRole('button', { name: 'Approve proposal & continue' }).click();
  await page.getByRole('button', { name: 'Start experiment demo' }).click();
  await page.getByRole('button', { name: 'Complete next demo step' }).click();
  await expect.poll(async () => (await projectState(page)).experiments.filter((run: { status: string }) => run.status === 'Completed').length).toBe(1);

  // Pause the active run; no timer may advance it while paused.
  await page.getByRole('button', { name: 'Pause', exact: true }).click();
  await expect(page.getByRole('status')).toContainText('Demo paused. Existing artifacts are preserved.');
  await expect(page.getByRole('button', { name: 'Complete next demo step' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Start experiment demo' })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Resume' })).toBeVisible();

  let project = await projectState(page);
  expect(project.run.status).toBe('Paused');
  expect(project.experiments.find((run: { status: string }) => run.status === 'Paused')).toBeTruthy();

  // Paused state and the completed artifact survive a full reload.
  await page.reload();
  await openOwnedProject(page);
  await goToExperiments(page);
  await expect(page.getByRole('button', { name: 'Resume' })).toBeVisible();
  await expect(page.getByText('1 completed · 0 failed')).toBeVisible();

  await page.getByRole('button', { name: 'Resume' }).click();
  await expect(page.getByRole('status')).toContainText('Demo resumed. Existing artifacts are preserved.');
  await expect(page.getByRole('button', { name: 'Complete next demo step' })).toBeEnabled();
  await page.getByRole('button', { name: 'Complete next demo step' }).click();
  await expect.poll(async () => (await projectState(page)).experiments.filter((run: { status: string }) => run.status === 'Completed').length).toBe(2);

  // Cancellation retains both completed results and the paper/proposal history.
  await page.getByRole('button', { name: 'Stop' }).click();
  const stopDialog = page.getByRole('dialog', { name: 'Stop this demo run?' });
  await expect(stopDialog).toBeVisible();
  await stopDialog.getByRole('button', { name: 'Confirm stop demo' }).click();

  await expect(page.getByRole('status')).toContainText('Demo cancelled. Existing artifacts are preserved.');
  project = await projectState(page);
  expect(project.run.status).toBe('Cancelled');
  expect(project.experiments.filter((run: { status: string }) => run.status === 'Completed')).toHaveLength(2);
  expect(project.experiments.filter((run: { status: string }) => run.status === 'Cancelled')).toHaveLength(1);
  expect(project.snapshots).toHaveLength(1);
  await expect(page.getByRole('button', { name: 'Start experiment demo' })).toBeDisabled();

  // Cancelled state persists after reload too.
  await page.reload();
  await openOwnedProject(page);
  await goToExperiments(page);
  await expect(page.getByText('2 completed · 0 failed')).toBeVisible();
  project = await projectState(page);
  expect(project.run.status).toBe('Cancelled');
  expect(project.experiments.filter((run: { status: string }) => run.status === 'Completed')).toHaveLength(2);
});
