import { readFileSync } from 'node:fs'
import { expect, test } from '@playwright/test'

const meta = JSON.parse(readFileSync(new URL('./data/meta.json', import.meta.url), 'utf8'))

test('a visitor can choose a person, look around and change nothing', async ({ page, baseURL }) => {
  const errors = []
  const outside = []
  page.on('console', (message) => message.type() === 'error' && errors.push(message.text()))
  page.on('pageerror', (error) => errors.push(error.message))
  page.on('request', (request) => request.url().startsWith(baseURL) || outside.push(request.url()))

  const response = await page.goto('/')
  expect(response.headers()['content-security-policy']).toContain("default-src 'self'")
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

  expect(errors).toEqual([])
  expect(outside).toEqual([])
})
