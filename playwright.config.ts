import { defineConfig } from '@playwright/test';

// Local E2E: starts its own gateway on a dedicated port with the SYNTHETIC sample
// research root (`npm run sample`), so tests never touch a deployment with real data.
const PORT = Number(process.env.AICONF_TEST_PORT || 18447);
const BASE = `http://127.0.0.1:${PORT}`;

export default defineConfig({
  testDir: './tests/e2e',
  globalSetup: './tests/e2e/global-setup.ts',
  fullyParallel: false,
  workers: 1,
  timeout: 120_000,
  expect: { timeout: 15_000 },
  reporter: [['list']],
  use: {
    baseURL: BASE,
    browserName: 'chromium',
    viewport: { width: 1440, height: 900 },
    acceptDownloads: true,
    actionTimeout: 15_000,
    navigationTimeout: 30_000,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [{ name: 'chromium' }],
  webServer: {
    command: `python3 backend/server.py --port ${PORT}`,
    url: BASE,
    reuseExistingServer: false,
    timeout: 120_000,
    env: {
      AICONF_RESEARCH_ROOT: '.local/sample/root',
      AICONF_PROJECTS_CONFIG: '.local/sample/projects.json',
      AICONF_STATE_DIR: '.local/test-state',
      AICONF_PASSWORD_HASH_FILE: '',
      AICONF_OPERATOR_HASH_FILE: '',
      AICONF_PUBLIC_HOST: '',
    },
  },
});
