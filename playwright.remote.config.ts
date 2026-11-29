import { defineConfig } from '@playwright/test';
import base from './playwright.config';

// Run the browser suite against an already deployed gateway:
//   AICONF_TEST_URL=https://workspace.example.org AICONF_PASSWORD=... npm run test:remote
// AICONF_PASSWORD is only needed when the site password is enabled.
const url = process.env.AICONF_TEST_URL;
if (!url) throw new Error('Set AICONF_TEST_URL to the deployed workspace URL.');

export default defineConfig({
  ...base,
  webServer: undefined,
  use: { ...base.use, baseURL: url, ...(process.env.AICONF_PASSWORD ? { storageState: 'test-results/.auth.json' } : {}) },
});
