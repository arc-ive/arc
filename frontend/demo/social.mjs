// Takes the picture that links to the site show. Run after `npm run build:demo` when the first screen changes.
import { fileURLToPath } from 'node:url'
import { chromium } from '@playwright/test'
import { serve } from './serve.mjs'

const server = await serve(4182)
const browser = await chromium.launch()
const page = await browser.newPage({ viewport: { width: 1200, height: 630 } })
await page.goto('http://127.0.0.1:4182/')
await page.waitForTimeout(2500) // the marker finishes its first stroke
await page.screenshot({ path: fileURLToPath(new URL('./social.png', import.meta.url)) })
await browser.close()
server.close()
