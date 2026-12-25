// Smoke #3: a published skill run from the UI.
// Browser → Frontend → HTTP API → SkillExecutionService → result → UI.
import { test, expect } from '@playwright/test'
import { watchBrowserHealth, expectHealthyBrowser } from '../helpers/browser-health.js'
import { csrfHeaders } from '../helpers/api.js'
import { publishToolSkill } from '../helpers/skills.js'

const TENANT_ID = 'ref-acme-technologies'

test('skill executes end to end with visible result', async ({ page, request, context }) => {
  const health = watchBrowserHealth(page)
  // Generated per attempt: a CI retry must not collide with the name just created.
  const skillId = await publishToolSkill(request, await csrfHeaders(context), TENANT_ID, {
    name: `E2E Smoke Skill ${Date.now()}`,
    tool: 'check_service_health',
  })

  await page.goto(`/app/t/${TENANT_ID}/skills/${skillId}`)
  await page.getByRole('button', { name: 'Run procedure' }).click()

  await expect(page.getByText('Succeeded')).toBeVisible({ timeout: 30000 })
  await expectHealthyBrowser(health)
})
