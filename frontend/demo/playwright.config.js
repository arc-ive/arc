// Browser check of the built public site. Run `npm run build:demo` first.
import { defineConfig, devices } from '@playwright/test'

export default defineConfig({
  testDir: '.',
  testMatch: '*.spec.js',
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? 'github' : 'list',
  outputDir: '../test-results/demo',
  use: { ...devices['Desktop Chrome'], baseURL: 'http://127.0.0.1:4180', reducedMotion: 'reduce' },
  webServer: { command: 'node serve.mjs', url: 'http://127.0.0.1:4180', reuseExistingServer: false },
})
