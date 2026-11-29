import { expect, test } from '@playwright/test';

// UI contract tests for the Research Command panel. Gateway responses are stubbed here so the
// browser behaviour is deterministic and costs nothing; the real Pi Web path is exercised by
// artifacts/pyweb-integration/e2e-real.mjs.
const command = (over: Record<string, unknown> = {}) => ({
  id: 'cmd-20261126-120000-abcdef', project: 'sample', stage: 'paper', text: 'Revise section 3', createdAt: new Date().toISOString(),
  status: 'awaiting_confirmation', decision: null, ask: null, current: null, agent: 'Pi Web agent · test/model', cost: 0.1, tokens: 1000,
  jobIds: [], artifacts: [], recent: [], piwebReachable: true, error: null,
  phases: [{ index: 1, kind: 'plan', sessionId: '01a21800-0000-0000-0000-000000000000', toolMode: 'none', startedAt: new Date().toISOString(), state: 'finished', model: 'test/model' }],
  confirmation: { summary: 'Run one APD write', actions: ['apd_write_paper'], tools: ['apd_write_paper'], estimatedCost: 'one APD write', risk: 'new build', modifies: ['new APD build'], unparsed: false },
  ...over,
});

test('real project: command panel, live stream, approval request and automatic record refresh', async ({ page }) => {
  const catalog = await (await page.request.get('/api/live/catalog')).json();
  test.skip(!catalog.projects?.length, 'No real projects configured on this host');
  const target = catalog.projects[0];
  let catalogCalls = 0; let decision: unknown = null; let headers: Record<string, string> = {};
  await page.route('**/api/operator', r => r.fulfill({ json: { configured: true, authorized: true } }));
  await page.route('**/api/live/catalog', async r => {
    catalogCalls++;
    const copy = JSON.parse(JSON.stringify(catalog));
    if (catalogCalls > 1) { const p = copy.projects.find((x: { id: string }) => x.id === target.id); p.reviews.push({ ...p.reviews.at(-1), id: 'new-review-id' }); }
    await r.fulfill({ json: copy });
  });
  let streamCalls = 0;
  await page.route(`**/api/stream?project=${target.id}`, r => {
    streamCalls++;
    const body = `retry: 60000\n\nevent: commands\ndata: ${JSON.stringify([command({ project: target.id })])}\n\n` + (streamCalls === 1 ? 'event: records\ndata: {}\n\n' : '');
    return r.fulfill({ status: 200, headers: { 'Content-Type': 'text/event-stream' }, body });
  });
  await page.route('**/api/commands/*/decision', async r => {
    decision = r.request().postDataJSON(); headers = r.request().headers();
    await r.fulfill({ json: command({ status: 'executing', decision: { status: 'approved', at: new Date().toISOString(), note: '' }, current: { tool: 'starting', role: 'PiWeb is starting the execution session', detail: '' } }) });
  });
  await page.goto('/');
  await page.getByRole('button', { name: `Open real project ${target.name}` }).click();
  const panel = page.locator('.research-command');
  await expect(panel).toBeVisible();
  await expect(panel.getByRole('button', { name: /Send to PiWeb/ })).toBeVisible();
  const card = panel.locator('.cmd-card').first();
  await expect(card).toContainText('Needs your confirmation');
  await expect(card).toContainText('Run one APD write');
  await expect(card).toContainText('no tools (planning)');
  // The SSE "records" event triggers a catalog re-read and a visible notice, without a reload.
  await expect.poll(() => catalogCalls).toBeGreaterThanOrEqual(2);
  await expect(page.getByRole('status').filter({ hasText: 'New research records' })).toContainText(`${target.name}: +1 APR review`);
  await card.getByRole('button', { name: /Approve & execute/ }).click();
  await expect(card).toContainText('Executing approved plan');
  expect(decision).toEqual({ decision: 'approve', note: '' });
  expect(headers['x-aiconf-request']).toBe('1');
});

test('operator passcode is required before commands can be sent', async ({ page }) => {
  const catalog = await page.request.get('/api/live/catalog');
  const projects = catalog.ok() ? (await catalog.json()).projects : [];
  test.skip(!projects?.length, 'No real projects configured on this host');
  await page.route('**/api/operator', r => r.fulfill({ json: { configured: true, authorized: false } }));
  await page.route('**/api/stream?project=*', r => r.fulfill({ status: 200, headers: { 'Content-Type': 'text/event-stream' }, body: 'retry: 60000\n\nevent: commands\ndata: []\n\n' }));
  await page.goto('/');
  await page.getByRole('button', { name: `Open real project ${projects[0].name}` }).click();
  await expect(page.getByLabel('Operator passcode')).toBeVisible();
  await expect(page.getByRole('button', { name: /Send to PiWeb/ })).toHaveCount(0);
  // The gateway itself refuses commands without operator authorization.
  const refused = await page.request.post('/api/commands', { headers: { 'X-AIConf-Request': '1' }, data: { project: projects[0].id, stage: 'general', text: 'x' } });
  expect([403, 503]).toContain(refused.status());
});

test('demo projects never reach the command API', async ({ page }) => {
  const calls: string[] = [];
  page.on('request', r => { if (r.url().includes('/api/commands') || r.url().includes('/api/stream')) calls.push(r.method() + ' ' + r.url()); });
  await page.goto('/');
  await page.evaluate(() => localStorage.clear());
  await page.reload();
  await page.locator('.project-card').first().click();
  await expect(page.getByRole('heading', { level: 1, name: 'Research overview' })).toBeVisible();
  await expect(page.locator('.research-command')).toHaveCount(0);
  await page.getByRole('button', { name: 'Submit intervention task' }).isDisabled();
  expect(calls).toEqual([]);
});
