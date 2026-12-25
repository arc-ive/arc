import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

const path = (relative) => fileURLToPath(new URL(relative, import.meta.url))

// The public demo only: ship the security headers and drop the Google Fonts
// links, because the demo serves its own fonts and calls nothing outside itself.
const demoSite = {
  name: 'arc-demo-site',
  transformIndexHtml: (html) =>
    html.replace(/\s*<link\b[^>]*fonts\.(googleapis|gstatic)[^>]*>/g, ''),
  generateBundle() {
    this.emitFile({ type: 'asset', fileName: '_headers', source: readFileSync(path('demo/_headers'), 'utf8') })
  },
}

export default defineConfig(({ mode }) => ({
  plugins: [react(), tailwindcss(), mode === 'demo' && demoSite],
  resolve: {
    // The one switch between the real app and the public demo.
    alias: { 'demo-mode': path(mode === 'demo' ? 'src/demo/on' : 'src/demo/off') },
  },
  build: { outDir: mode === 'demo' ? 'dist-demo' : 'dist' },
  server: {
    proxy: {
      // Dev-only proxy: the FastAPI backend serves endpoints at the root
      // (no /api prefix). This proxy rewrites /api/* to /* so the frontend
      // can use a consistent /api base URL in development. In production,
      // a reverse proxy (nginx, Cloudflare, etc.) handles this routing.
      '/api': {
        target: 'http://localhost:8000',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
    },
  },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./src/test-setup.js'],
    css: true,
    include: ['src/**/*.{test,spec}.{js,jsx}'],
  },
}))
