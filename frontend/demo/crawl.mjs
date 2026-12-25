// Opens every page a person can reach: the app's own navigation first, then every
// link and every control found on each page. Used to record, and to check the result.
const MAX_PAGES = 150
const MAX_CONTROLS = 40

export function tracker(page) {
  let pending = 0
  page.on('request', () => (pending += 1))
  page.on('requestfinished', () => (pending -= 1))
  page.on('requestfailed', () => (pending -= 1))
  return async function settle() {
    let quiet = 0
    for (let waited = 0; quiet < 4 && waited < 200; waited += 1) {
      await page.waitForTimeout(100)
      quiet = pending <= 0 ? quiet + 1 : 0
    }
  }
}

export async function crawl(page, base, seeds) {
  const settle = tracker(page)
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

    const selects = page.locator('main select:visible:enabled')
    for (let i = 0; i < (await selects.count()); i += 1) {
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
