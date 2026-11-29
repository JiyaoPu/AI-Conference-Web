import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// `npm run dev` serves the UI on :5174 and proxies /api to the Python gateway.
export default defineConfig({
  plugins: [react()],
  server: { port: 5174, proxy: { '/api': process.env.AICONF_API_URL || 'http://127.0.0.1:18436' } },
});
