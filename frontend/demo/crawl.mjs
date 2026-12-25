// Opens every page a person can reach: the app's own navigation first, then every
// link and every control found on each page. Used to record, and to check the result.
import { readFileSync } from 'node:fs'
import { personalNav, platformNav, tenantRoutesForCapabilities } from '../src/components/shell/navigation.js'

const MAX_PAGES = 150
const MAX_CONTROLS = 40

/** The app's own navigation for a signed-in person, from the answer of /auth/me. */
export function seedsFor(me) {
  const membership = me.memberships[0]
  const can = (permission) => (membership?.permissions ?? []).includes(permission)
  return [
    '/app',
    ...personalNav.map((item) => item.to),
    ...(me.role ? platformNav.map((item) => item.to) : []),
    ...(membership
      ? tenantRoutesForCapabilities(can).map((item) => `/app/t/${membership.tenant_id}/${item.to}`)
      : []),
  ]
}

/** `pause` in ms: how often to look; four quiet looks mean the page is done. */
export function tracker(page, pause = 100) {
  const pending = new Set()
  page.on('request', (request) => {
    // A new page drops the requests of the last one, and the browser does not report the end of all of them.
    if (request.isNavigationRequest() && request.frame() === page.mainFrame()) pending.clear()
    pending.add(request)
  })
  page.on('requestfinished', (request) => pending.delete(request))
  page.on('requestfailed', (request) => pending.delete(request))
  return async function settle() {
    let quiet = 0
    for (let waited = 0; quiet < 4 && waited < 20_000 / pause; waited += 1) {
      await page.waitForTimeout(pause)
      quiet = pending.size === 0 ? quiet + 1 : 0
    }
  }
}

export async function crawl(page, base, seeds, onPage = () => {}, pause) {
  const settle = tracker(page, pause)
  const queue = [...seeds]
  const seen = new Set()
  const pathOf = () => new URL(page.url()).pathname
  const collect = async () => {
    const links = await page.locator('a[href^="/"]').evaluateAll((all) => all.map((a) => a.getAttribute('href')))
    queue.push(...links.filter((href) => href !== '/login'))
  }
  const open = async (path) => {
    await page.goto(base + path)
    await settle()
  }

  while (queue.length && seen.size < MAX_PAGES) {
    const path = queue.shift()
    if (seen.has(path)) continue
    seen.add(path)
    await open(path)
    const here = pathOf()
    seen.add(here)
    await onPage(here)
    await collect()

    const controls = page.locator('main button:visible:enabled')
    for (let i = 0; i < Math.min(await controls.count(), MAX_CONTROLS); i += 1) {
      await controls.nth(i).click({ timeout: 2000 }).catch(() => {})
      await settle()
      if (pathOf() !== here) {
        if (pathOf() !== '/login') queue.push(pathOf())
        await open(here)
        continue
      }
      await collect()
      await page.keyboard.press('Escape')
    }

    // The clicks above may have added rows with more lists (the skill editor), so start from a fresh page.
    const selects = page.locator('main select:visible:enabled')
    if (await selects.count()) await open(here)
    const lists = await selects.count()
    for (let i = 0; i < lists; i += 1) {
      const values = await selects.nth(i).locator('option').evaluateAll((all) => all.map((o) => o.value))
      for (const value of values) {
        await selects.nth(i).selectOption(value, { timeout: 2000 }).catch(() => {})
        await settle()
        await collect()
      }
    }
  }
  return seen
}

/** Walks the built demo as one person. Lists every page or control that breaks or was not recorded. */
export async function walkDemo(browser, base, person) {
  const recording = JSON.parse(readFileSync(new URL(`./data/person-${person.id}.json`, import.meta.url), 'utf8'))
  const context = await browser.newContext({ reducedMotion: 'reduce', viewport: { width: 1280, height: 900 } })
  await context.addInitScript((id) => sessionStorage.setItem('arc.demo.person', id), person.id)
  const page = await context.newPage()
  const problems = new Set()
  const report = (what) => problems.add(`${person.id} at ${new URL(page.url()).pathname}: ${what}`)
  page.on('pageerror', (error) => report(error.message))
  page.on('console', (message) => {
    const text = message.text()
    if (text.startsWith('demo: not recorded') || message.type() === 'error') report(text)
  })
  const pages = await crawl(page, base, seedsFor(recording.responses['/auth/me'].data), async () => {
    const shown = await page.locator('main').allInnerTexts()
    if (!shown.join('').trim()) report('the page is blank')
  }, 25) // The built site answers from memory, so it needs no longer pause.
  await context.close()
  return { pages: pages.size, problems: [...problems] }
}
