import { expect, test, type Page } from '@playwright/test';

const STORAGE_KEY = 'ai-conference-workspace-v1';

async function fresh(page: Page) {
  await page.goto('/');
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();
}

async function startExampleRun(page: Page) {
  await page.getByRole('button', { name: 'New Project' }).click();
  await page.getByRole('button', { name: 'Use the Agentic Edge Intelligence example' }).click();
  await page.getByRole('button', { name: 'Start research' }).click();
  await page.getByRole('button', { name: 'Approve proposal & continue' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Experiments' })).toBeVisible();
  await page.getByRole('button', { name: 'Start experiment demo' }).click();
  await expect(page.getByRole('button', { name: 'Complete next demo step' })).toBeVisible();
}

async function newestProject(page: Page) {
  return page.evaluate((key) => {
    const state = JSON.parse(localStorage.getItem(key) ?? '{}');
    return state.projects[0];
  }, STORAGE_KEY);
}

test('failure is explicit and a retried run completes only after another step', async ({ page }) => {
  await fresh(page);
  await startExampleRun(page);

  await page.getByRole('button', { name: 'Test failure state' }).click();
  await expect(page.getByRole('status')).toContainText('Demo failure injected. Use Retry to recover.');

  let project = await newestProject(page);
  expect(project.run.status).toBe('Failed');
  expect(project.experiments).toHaveLength(1);
  expect(project.experiments[0].status).toBe('Failed');
  expect(project.experiments.filter((run: { status: string }) => run.status === 'Completed')).toHaveLength(0);

  // Failed work cannot be advanced or started over until it is retried.
  await expect(page.getByRole('button', { name: 'Complete next demo step' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Start experiment demo' })).toBeDisabled();
  await expect(page.locator('table tbody tr')).toHaveCount(1);
  await expect(page.locator('table tbody tr')).toContainText('Failed');

  await page.getByRole('button', { name: /Details/ }).click();
  const details = page.getByRole('dialog', { name: 'EXP-001 · Demo run details' });
  await expect(details).toBeVisible();
  await expect(details).toContainText('Demo failure injection: simulated device memory limit exceeded.');
  await details.getByRole('button', { name: 'Close dialog' }).click();

  // Retry only stages the same run; it must not fabricate a result.
  await page.getByRole('button', { name: 'Retry' }).click();
  await expect(page.getByRole('status')).toContainText('Run staged for retry.');
  project = await newestProject(page);
  expect(project.run.status).toBe('Running');
  expect(project.experiments).toHaveLength(1);
  expect(project.experiments[0].status).toBe('Running');

  await page.getByRole('button', { name: 'Complete next demo step' }).click();
  await expect.poll(async () => {
    const current = await newestProject(page);
    return current.experiments.filter((run: { status: string }) => run.status === 'Completed').length;
  }).toBe(1);

  project = await newestProject(page);
  expect(project.experiments[0].status).toBe('Completed');
  expect(project.experiments[0].accuracy).toBe(74.2);
  expect(project.experiments[0].error).toBeUndefined();
  await expect(page.locator('table tbody tr').first()).toContainText('74.20%');
});
