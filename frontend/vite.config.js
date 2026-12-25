import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { siteFacts } from './demo/readme.mjs'

const path = (relative) => fileURLToPath(new URL(relative, import.meta.url))

// The address in the social preview, which must be absolute. Change it with the README's demo link.
const SITE = 'https://arc-company-brain.pages.dev'
const TITLE = 'ARC: your company already wrote the rules'
const DESCRIPTION =
  'ARC turns a company\'s documents into step-by-step procedures that an AI agent can follow. Every rule keeps the sentence it came from, and a person approves what matters.'

// The public site only: its own entry, title and icon, the security headers, and no Google Fonts
// links, because the site serves its own fonts and calls nothing outside itself.
const demoSite = {
  name: 'arc-demo-site',
  config: () => ({ define: { __SITE_FACTS__: JSON.stringify(siteFacts()) } }),
  transformIndexHtml: {
    order: 'pre',
    handler: (html) =>
      html
        .replace(/\s*<link\b[^>]*fonts\.(googleapis|gstatic)[^>]*>/g, '')
        .replace('/src/main.jsx', '/src/demo/on/entry.jsx')
        .replace('/favicon.svg', '/site-icon.svg')
        .replace('content="#f6f7f9"', 'content="#1f3be0"')
        .replace(
          '<title>Arc</title>',
          `<title>${TITLE}</title>
    <meta name="description" content="${DESCRIPTION}" />
    <meta property="og:type" content="website" />
    <meta property="og:title" content="${TITLE}" />
    <meta property="og:description" content="${DESCRIPTION}" />
    <meta property="og:url" content="${SITE}/" />
    <meta property="og:image" content="${SITE}/social.png" />
    <meta property="og:image:width" content="1200" />
    <meta property="og:image:height" content="630" />
    <meta property="og:image:alt" content="A refund policy with a rule marked in yellow, next to the words: Your company already wrote the rules. ARC makes them run." />
    <meta name="twitter:card" content="summary_large_image" />`,
        )
        .replace(
          '<div id="root"></div>',
          `<div id="root"></div>
    <noscript><p>${DESCRIPTION} This page needs JavaScript. The code and the documentation are at <a href="https://github.com/crystalknife/arc">github.com/crystalknife/arc</a>.</p></noscript>`,
        ),
  },
  generateBundle() {
    for (const [fileName, source] of [
      ['_headers', 'demo/_headers'],
      ['site-icon.svg', 'demo/site-icon.svg'],
      ['social.png', 'demo/social.png'],
    ]) {
      this.emitFile({ type: 'asset', fileName, source: readFileSync(path(source)) })
    }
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
