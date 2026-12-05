/// <reference types="vitest" />
import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
import path from 'path';

// Node 25 turned its built-in Web Storage on by default (Node CLI docs, `--no-experimental-webstorage`:
// "The feature is now enabled by default", v25.0.0). Without `--localstorage-file`, the global
// `localStorage` of Node is a broken object that hides the one of jsdom, so tests that call
// `localStorage.clear()` fail. The flag does not exist before Node 22.4, so only newer Node gets it (FRE-1809).
const nodeMajor = Number(process.versions.node.split('.')[0]);
const execArgv = nodeMajor >= 25 ? ['--no-experimental-webstorage'] : [];

export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/__tests__/setup.ts'],
    exclude: ['e2e/**', 'node_modules/**'],
    execArgv,
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
});
