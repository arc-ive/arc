import { readFileSync } from 'node:fs'
import { expect, test } from '@playwright/test'
import { END } from '../src/demo/on/site/timeline.js'
import { walkDemo } from './crawl.mjs'

const people = JSON.parse(readFileSync(new URL('./people.json', import.meta.url), 'utf8'))
const meta = JSON.parse(readFileSync(new URL('./data/meta.json', import.meta.url), 'utf8'))

/** Collects what must stay empty: errors, and requests to anywhere else. */
function watch(page, baseURL) {
  const wrong = []
  page.on('console', (message) => message.type() === 'error' && wrong.push(message.text()))
  page.on('pageerror', (error) => wrong.push(error.message))
  page.on('request', (request) => request.url().startsWith(baseURL) || wrong.push(request.url()))
  return wrong
}

test('a visitor can choose a person, look around and change nothing', async ({ page, baseURL }) => {
  const wrong = watch(page, baseURL)

  const response = await page.goto('/')
  expect(response.headers()['content-security-policy']).toContain("default-src 'self'")
  await page.getByRole('link', { name: 'See the demo' }).first().click()
  await expect(page.getByRole('heading', { name: 'Choose who to be' })).toBeVisible()
  await expect(page.getByText('Sample data · recorded · read-only')).toBeVisible()

  await page.getByRole('button', { name: /^Employee/ }).click()
  await expect(page).toHaveURL(/\/home$/)

  await page.getByRole('link', { name: 'Switch person' }).click()
  await page.getByRole('button', { name: /^Company administrator/ }).click()
  await expect(page).toHaveURL(/\/overview$/)
  const workspace = new URL(page.url()).pathname.replace(/\/overview$/, '')

  await page.goto(`${workspace}/knowledge`)
  await page.getByRole('link', { name: /^\d+\s*Acme Technologies Leave Policy/ }).first().click()
  await expect(page.getByRole('heading', { level: 1, name: /Leave Policy/ })).toBeVisible()
  const document = page.url()

  await page.getByRole('button', { name: 'Edit' }).click()
  await page.getByRole('textbox', { name: 'Source' }).fill('Changed')
  await page.getByRole('button', { name: 'Save' }).click()
  await expect(page.getByRole('status').getByText('This demo is read-only')).toBeVisible()

  await page.goto(document)
  await expect(page.getByRole('heading', { level: 1, name: /Leave Policy/ })).toBeVisible()

  await page.goto(`${workspace}/ask`)
  if (meta.answers) {
    await page.getByRole('button', { name: meta.questions[0] }).click()
    await expect(page.getByRole('heading', { name: /^Sources/ })).toBeVisible()
    await page.getByRole('textbox', { name: 'Ask Arc' }).fill('Something nobody recorded?')
    await page.keyboard.press('Enter')
    await expect(page.getByText('This demo only answers the listed questions.')).toBeVisible()
  } else {
    await expect(page.getByText('Answers are not recorded yet.')).toBeVisible()
    await expect(page.getByRole('textbox', { name: 'Ask Arc' })).toHaveCount(0)
  }

  expect(wrong).toEqual([])
})

test.describe('the front page', () => {
  const act = (page) => page.locator('.stage').getAttribute('data-act')
  const story = (page) => page.getByRole('region', { name: 'From a policy to a procedure' })

  test('plays the story with the scroll, and tells it in words too', async ({ page, baseURL }) => {
    const wrong = watch(page, baseURL)
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    await page.goto('/')
    await expect(page.getByRole('heading', { level: 1 })).toContainText('Your company already wrote')
    await expect(story(page).getByRole('listitem').filter({ hasText: 'The manager says yes' })).toHaveCount(1)
    await expect(story(page)).toContainText('Order 1057 was delivered more than 30 days ago.')

    expect(await act(page)).toBe('hero')
    await page.evaluate(() => {
      const end = document.querySelector('.story').offsetHeight - document.querySelector('.stage').offsetHeight
      window.scrollTo({ top: end, behavior: 'instant' })
    })
    await expect.poll(() => act(page)).toBe('refuse')
    await page.evaluate(() => window.scrollTo({ top: 0, behavior: 'instant' }))
    await expect.poll(() => act(page)).toBe('hero')

    // The slider, without a pointer.
    const modules = page.getByRole('group', { name: /^Modules/ })
    await modules.focus()
    await page.keyboard.press('ArrowRight')
    await page.keyboard.press('ArrowRight')
    await expect(modules).toHaveAttribute('data-at', '2')
    await page.getByRole('button', { name: 'Previous module' }).click()
    await expect(modules).toHaveAttribute('data-at', '1')

    await page.getByRole('button', { name: 'Approve as Asha' }).click()
    await expect(page.getByText('someone else has to decide')).toBeVisible()
    expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(0)
    expect(wrong).toEqual([])
  })

  test('never stamps over the words, at any width', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    for (const [width, height] of [[360, 640], [390, 760], [768, 1024], [1000, 700], [1280, 720], [1440, 900], [1920, 1080]]) {
      await page.setViewportSize({ width, height })
      await page.goto('/')
      await expect(page.locator('.stage')).toBeVisible()
      for (const at of [6, 6.6]) {
        const covered = await page.evaluate(async ([at, END]) => {
          const length = document.querySelector('.story').offsetHeight - document.querySelector('.stage').offsetHeight
          window.scrollTo({ top: (length * at) / END, behavior: 'instant' })
          await new Promise((resolve) => setTimeout(resolve, 900)) // the stamp has landed
          const stamp = document.querySelector('.step .stamp').getBoundingClientRect()
          const words = document.createTreeWalker(document.querySelector('.stack'), NodeFilter.SHOW_TEXT)
          const under = []
          while (words.nextNode()) {
            const { parentElement } = words.currentNode
            // The answer lies on top of the question by now.
            if (parentElement.matches('.stamp, [data-kind="approval"] .step-rule')) continue
            const range = document.createRange()
            range.selectNodeContents(words.currentNode)
            const box = range.getBoundingClientRect()
            const apart = box.right <= stamp.left || box.left >= stamp.right || box.bottom <= stamp.top || box.top >= stamp.bottom
            if (!apart) under.push(words.currentNode.data)
          }
          return under
        }, [at, END])
        expect(covered, `${width} px at ${at}`).toEqual([])
      }
    }
  })

  test('stands still and complete when a visitor wants less motion', async ({ page, baseURL }) => {
    const wrong = watch(page, baseURL)
    await page.goto('/')
    await expect(page.locator('.stage')).toHaveCount(0)
    await expect(story(page).getByText('Posted: Refund 14,500 approved.')).toBeVisible()
    await expect(page.getByRole('heading', { name: 'Company Brain' })).toHaveCount(1)
    expect(wrong).toEqual([])
  })

  test('shows the still version when the scene cannot start', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    await page.addInitScript(() => {
      window.getComputedStyle = () => {
        throw new Error('broken on purpose')
      }
    })
    await page.goto('/')
    await expect(page.locator('.stage')).toHaveCount(0)
    await expect(story(page).getByText('Posted: Refund 14,500 approved.')).toBeVisible()
  })
})

for (const person of people) {
  test(`every page of the demo works for ${person.id}`, async ({ browser, baseURL }) => {
    test.setTimeout(300_000)
    const { pages, problems } = await walkDemo(browser, baseURL, person)
    expect(problems).toEqual([])
    expect(pages).toBeGreaterThan(3)
  })
}
