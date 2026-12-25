// Phase 3A: approval lifecycle end to end.
// Requester (ops-user) runs a skill with a gated tool → pending approval → decider
// (company-admin) approves in the queue → requester continues → replay refused. Reject path too.
// Four-eyes is real: requester and decider are different principals in isolated browser contexts.
import { test, expect } from '@playwright/test'
import { watchBrowserHealth, expectHealthyBrowser } from '../helpers/browser-health.js'
import { apiUrl, csrfHeaders } from '../helpers/api.js'
import { requesterContext, deciderContext } from '../helpers/two-users.js'
import { publishToolSkill } from '../helpers/skills.js'

const TENANT_ID = 'ref-acme-technologies'

async function triggerApproval(page, skillId, justification) {
  await page.goto(`/app/t/${TENANT_ID}/skills/${skillId}`)
  await page.getByLabel('Justification').fill(justification)
  const submitted = page.waitForResponse(
    (response) =>
      response.url().includes(`/skills/${skillId}/runs`) && response.request().method() === 'POST',
  )
  await page.getByRole('button', { name: 'Run procedure' }).click()
  const run = await (await submitted).json()
  expect(run.status).toBe('approval_required')
  return run.id
}

test('approve → resume executes → replay refused; reject path refused', async ({ browser }) => {
  // Generated per attempt, not per module: a CI retry re-runs in the same
  // worker with the module already loaded, and a stale name would collide
  // with the UNIQUE(tenant_id, name, version) skill row just created.
  const STAMP = `${Date.now()}`
  const JUSTIFICATION = `e2e approval ${STAMP}`
  const requester = await requesterContext(browser)
  const decider = await deciderContext(browser)
  const requesterPage = await requester.newPage()
  const deciderPage = await decider.newPage()
  const health = watchBrowserHealth(requesterPage)

  const requesterApi = requester.request
  const deciderApi = decider.request
  const headers = await csrfHeaders(requester)
  const deciderHeaders = await csrfHeaders(decider)
  // Created as company-admin: ops-user runs skills but cannot publish them.
  const skillId = await publishToolSkill(deciderApi, deciderHeaders, TENANT_ID, {
    name: `E2E Approval Skill ${STAMP}`,
    tool: 'grant_temporary_access',
    input: { justification: '{inputs.justification}' },
    inputs: [{ name: 'justification', label: 'Justification' }],
  })
  const resumeRun = (runId) =>
    requesterApi.post(`${apiUrl()}/tenants/${TENANT_ID}/skill-runs/${runId}/resume`, { headers })

  // 1. Requester triggers gated tool through the real UI.
  const runId = await triggerApproval(requesterPage, skillId, JUSTIFICATION)

  // 2. Decider sees the pending approval with its metadata.
  await deciderPage.goto(`/app/t/${TENANT_ID}/approvals`)
  const row = deciderPage.locator('li', { hasText: JUSTIFICATION })
  await expect(row).toBeVisible({ timeout: 15000 })
  await expect(row.getByText('Grant temporary access')).toBeVisible()

  // 3. Decider approves; decision column vanishes, status badge flips.
  await row.getByRole('button', { name: 'Approve', exact: true }).click()
  await expect(row.getByRole('button', { name: 'Approve', exact: true })).toBeHidden({
    timeout: 15000,
  })
  await expect(row.getByText('approved', { exact: true })).toBeVisible()

  // 4. Requester continues → executes.
  const resume = await resumeRun(runId)
  expect(resume.ok(), `resume failed: ${await resume.text()}`).toBeTruthy()
  expect((await resume.json()).status).toBe('succeeded')

  // 5. A finished run cannot be continued again.
  expect((await resumeRun(runId)).status()).toBe(409)

  // 6. Reject path: second approval, decider rejects, the run ends refused.
  const justification2 = `e2e reject ${STAMP}`
  const runId2 = await triggerApproval(requesterPage, skillId, justification2)

  await deciderPage.goto(`/app/t/${TENANT_ID}/approvals`)
  const row2 = deciderPage.locator('li', { hasText: justification2 })
  await expect(row2).toBeVisible({ timeout: 15000 })
  await row2.getByRole('button', { name: 'Reject', exact: true }).click()
  await expect(row2.getByRole('button', { name: 'Reject', exact: true })).toBeHidden({
    timeout: 15000,
  })
  await expect(row2.getByText('rejected', { exact: true })).toBeVisible()

  expect((await (await resumeRun(runId2)).json()).status).toBe('refused')

  await expectHealthyBrowser(health)
  await requester.close()
  await decider.close()
})
