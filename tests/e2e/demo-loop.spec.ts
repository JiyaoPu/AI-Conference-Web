import { expect, test, type Page } from '@playwright/test';
import { readFile } from 'node:fs/promises';

const STORAGE_KEY = 'ai-conference-workspace-v1';

type DemoProject = {
  title: string;
  run: { stage: string; status: string; experimentTarget: number };
  proposals: Array<{ id: string; focus: string; revision: number }>;
  snapshots: Array<{ id: string; proposal: { id: string; focus: string; revision: number } }>;
  experiments: Array<{ id: number; status: string; accuracy: number }>;
  papers: Array<{ id: number; change: string }>;
  reviews: Array<{ paper: number; scores: Record<string, number> }>;
  resolved: string[];
  decisions: Array<{ id: string; status: string }>;
};

async function fresh(page: Page) {
  await page.goto('/');
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await expect(page.getByRole('heading', { level: 1, name: /Good ideas deserve/ })).toBeVisible();
}

async function createExampleProject(page: Page) {
  await page.getByRole('button', { name: 'New Project' }).click();
  await expect(page.getByRole('dialog', { name: 'Start a new research project' })).toBeVisible();
  await page.getByRole('button', { name: 'Use the Agentic Edge Intelligence example' }).click();
  await page.getByRole('button', { name: 'Start research' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Research Proposal' })).toBeVisible();
}

async function newestProject(page: Page): Promise<DemoProject> {
  return page.evaluate((key) => {
    const state = JSON.parse(localStorage.getItem(key) ?? '{}');
    return state.projects[0];
  }, STORAGE_KEY);
}

async function completedCount(page: Page) {
  const project = await newestProject(page);
  return project.experiments.filter((run) => run.status === 'Completed').length;
}

async function advanceTo(page: Page, target: number) {
  for (let guard = 0; guard < 25; guard += 1) {
    const before = await completedCount(page);
    if (before >= target) return;
    const next = page.getByRole('button', { name: 'Complete next demo step' });
    await expect(next).toBeEnabled();
    await next.click();
    await expect.poll(() => completedCount(page)).toBeGreaterThan(before);
  }
  throw new Error(`Could not advance the demo to ${target} completed runs`);
}

async function goTo(page: Page, name: RegExp) {
  await page.getByRole('navigation', { name: 'Research workflow' }).getByRole('button', { name }).click();
}

test.describe('new-project demo loop', () => {
  test('example goal through Paper v2, APR, history and final export', async ({ page }) => {
    await fresh(page);
    await createExampleProject(page);

    await expect(page.getByRole('heading', { name: 'One goal. Three research directions.' })).toBeVisible();
    await expect(page.locator('.proposal-card')).toHaveCount(3);

    // Edit candidate B before approving it.
    await page.getByRole('button', { name: 'Select proposal B' }).click();
    await expect(page.locator('.proposal-card.selected')).toContainText('Federated Agent Distillation');
    await page.getByRole('button', { name: 'Edit candidate' }).click();
    const editDialog = page.getByRole('dialog', { name: 'Edit candidate · new revision' });
    await expect(editDialog).toBeVisible();
    await editDialog.locator('textarea').first().fill('Frozen E2E focus: confidence-weighted edge distillation.');
    await editDialog.getByRole('button', { name: 'Save candidate revision' }).click();
    await expect(page.getByText('Frozen E2E focus: confidence-weighted edge distillation.')).toBeVisible();

    // Approval freezes a snapshot but must not auto-start an experiment.
    await page.getByRole('button', { name: 'Approve proposal & continue' }).click();
    await expect(page.getByRole('heading', { level: 1, name: 'Experiments' })).toBeVisible();

    let project = await newestProject(page);
    expect(project.snapshots).toHaveLength(1);
    expect(project.snapshots[0].proposal.id).toBe('B');
    expect(project.snapshots[0].proposal.focus).toContain('Frozen E2E focus');
    expect(project.run.status).toBe('Pending');
    expect(project.experiments).toHaveLength(0);
    await expect(page.getByText('No experiments yet')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Start experiment demo' })).toBeEnabled();

    // A later candidate edit cannot mutate the approved snapshot.
    await goTo(page, /^Research Proposal/);
    await page.getByRole('button', { name: 'Edit candidate' }).click();
    await page
      .getByRole('dialog', { name: 'Edit candidate · new revision' })
      .locator('textarea')
      .first()
      .fill('Second edit after approval; snapshot must stay frozen.');
    await page.getByRole('button', { name: 'Save candidate revision' }).click();
    await expect(page.getByText('Second edit after approval; snapshot must stay frozen.')).toBeVisible();

    project = await newestProject(page);
    expect(project.snapshots[0].proposal.focus).toContain('Frozen E2E focus');
    expect(project.snapshots[0].proposal.focus).not.toContain('Second edit');
    expect(project.proposals.find((candidate) => candidate.id === 'B')?.focus).toContain('Second edit');
    await expect(page.getByRole('heading', { name: 'Immutable approved snapshots' })).toBeVisible();

    // Start the run explicitly, then advance through ten user-triggered steps.
    await goTo(page, /^Experiments/);
    await page.getByRole('button', { name: 'Start experiment demo' }).click();
    await expect.poll(async () => (await newestProject(page)).experiments[0]?.status).toBe('Running');
    await advanceTo(page, 10);

    project = await newestProject(page);
    expect(project.experiments).toHaveLength(10);
    expect(project.experiments.every((run) => run.status === 'Completed')).toBe(true);
    expect(project.run.status).toBe('Completed');
    await expect(page.getByRole('button', { name: 'Generate demo draft' })).toBeEnabled();

    await page.getByRole('button', { name: 'Generate demo draft' }).click();
    await expect(page.getByRole('heading', { level: 1, name: 'Auto Paper Draft' })).toBeVisible();
    await expect(page.getByLabel('Paper version')).toHaveValue('1');
    project = await newestProject(page);
    expect(project.papers).toHaveLength(1);

    // Mock APR: seven independent dimensions and two human-actionable findings.
    await page.getByRole('button', { name: /Run demo review/ }).click();
    await expect(page.getByRole('heading', { level: 1, name: 'Auto Paper Review' })).toBeVisible();
    await expect(page.locator('.score-list > div')).toHaveCount(7);
    await expect(page.getByText(/no aggregate/i)).toBeVisible();
    await expect(page.locator('.finding')).toHaveCount(2);
    project = await newestProject(page);
    expect(project.reviews).toHaveLength(1);
    expect(Object.keys(project.reviews[0].scores)).toHaveLength(7);

    // Approve both APR follow-ups explicitly. The second approval deduplicates
    // staging, so exactly two additional demo steps remain.
    await page.getByRole('button', { name: /Request additional experiment/ }).first().click();
    await expect(page.getByRole('dialog', { name: 'Approve APR follow-up experiments' })).toBeVisible();
    await page.getByRole('button', { name: 'Approve & stage demo experiments' }).click();
    await expect(page.getByRole('heading', { level: 1, name: 'Experiments' })).toBeVisible();

    project = await newestProject(page);
    expect(project.experiments).toHaveLength(11);
    expect(project.experiments.filter((run) => run.status === 'Running')).toHaveLength(1);
    expect(project.run.experimentTarget).toBe(12);
    expect(project.resolved).toContain('ablation-1-experiment');

    // Finish the first approved pair before the second follow-up can be staged.
    await advanceTo(page, 12);
    project = await newestProject(page);
    expect(project.experiments).toHaveLength(12);
    expect(project.experiments.every((run) => run.status === 'Completed')).toBe(true);
    expect(project.run.status).toBe('Completed');

    await goTo(page, /^Auto Paper Review/);
    await expect(page.getByRole('button', { name: /Request additional experiment/ })).toHaveCount(1);
    await page.getByRole('button', { name: /Request additional experiment/ }).first().click();
    await page.getByRole('button', { name: 'Approve & stage demo experiments' }).click();
    await expect(page.getByRole('heading', { level: 1, name: 'Experiments' })).toBeVisible();

    project = await newestProject(page);
    expect(project.resolved).toContain('ablation-1-experiment');
    expect(project.resolved).toContain('context-1-experiment');
    expect(project.decisions.filter((decision) => decision.status === 'approved')).toHaveLength(3);
    expect(project.experiments).toHaveLength(13);
    expect(project.run.experimentTarget).toBe(14);

    await advanceTo(page, 14);
    project = await newestProject(page);
    expect(project.experiments).toHaveLength(14);
    expect(project.experiments.every((run) => run.status === 'Completed')).toBe(true);
    expect(project.run.status).toBe('Completed');

    // Paper v2 after the approved evidence loop.
    await page.getByRole('button', { name: 'Generate demo draft' }).click();
    await expect(page.getByRole('heading', { level: 1, name: 'Auto Paper Draft' })).toBeVisible();
    await expect(page.getByLabel('Paper version')).toHaveValue('2');
    await expect(page.getByText('APR-driven revision with additional robustness evidence')).toBeVisible();
    await expect(page.locator('.version-list > div')).toHaveCount(2);
    project = await newestProject(page);
    expect(project.papers.map((paper) => paper.id)).toEqual([1, 2]);

    await page.getByRole('button', { name: /Run demo review/ }).click();
    await expect(page.getByRole('heading', { level: 1, name: 'Auto Paper Review' })).toBeVisible();
    await expect(page.getByLabel('Review paper version')).toHaveValue('2');
    project = await newestProject(page);
    expect(project.reviews.map((review) => review.paper)).toEqual([1, 2]);

    // Compare recorded evidence: iteration 10 is bound to Paper v1 and
    // iteration 12 is bound to Paper v2, so both APR records are comparable.
    await goTo(page, /^Iteration History/);
    await page.getByLabel('Compare from iteration').selectOption('10');
    await page.getByLabel('Compare to iteration').selectOption('14');
    await expect(page.locator('.comparison-grid')).toContainText('+3.26 pp');
    await expect(page.locator('.mini-scores')).toContainText('Claims supported4 → 6');
    await expect(page.locator('.mini-scores')).toContainText('Experimental soundness6 → 8');
    await expect(page.getByText('No pair of bound reviews available')).toHaveCount(0);

    // Final manuscript and downloadable demo package.
    await goTo(page, /^Final Paper/);
    await expect(page.getByRole('heading', { level: 1, name: 'Final Paper' })).toBeVisible();
    await expect(page.getByLabel('Paper version')).toHaveValue('2');

    const downloadPromise = page.waitForEvent('download');
    await page.getByRole('button', { name: /Finalize & export demo/ }).click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toBe('ai-conference-demo-package.json');
    const downloadPath = await download.path();
    expect(downloadPath).toBeTruthy();
    const exported = JSON.parse(await readFile(downloadPath!, 'utf8'));
    expect(exported.papers).toHaveLength(2);
    expect(exported.reviews).toHaveLength(2);
    expect(exported.snapshots).toHaveLength(1);
    expect(exported.experiments).toHaveLength(14);
    expect(exported.run.stage).toBe('final');
    expect(exported.run.status).toBe('Completed');
    expect(exported.events.at(-1).title).toBe('Demo research package finalized');

    await expect.poll(async () => (await newestProject(page)).run.stage).toBe('final');
    project = await newestProject(page);
    expect(project.run.status).toBe('Completed');
  });
});
