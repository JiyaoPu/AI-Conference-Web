import { request, type FullConfig } from '@playwright/test';

// When the target site is password protected, sign in once and share the
// session cookie with every test. The password comes from the environment only.
export default async function globalSetup(config: FullConfig) {
  const password = process.env.AICONF_PASSWORD;
  if (!password) return;
  const baseURL = config.projects[0].use.baseURL!;
  const context = await request.newContext({ baseURL, maxRedirects: 0 });
  const response = await context.post('/__login', { form: { password } });
  if (response.status() !== 303) throw new Error(`Password sign-in failed with HTTP ${response.status()}`);
  await context.storageState({ path: 'test-results/.auth.json' });
  await context.dispose();
}
