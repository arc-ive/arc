// A published one-tool skill, created through the API.
import { expect } from '@playwright/test'
import { apiUrl } from './api.js'

export async function publishToolSkill(api, headers, tenantId, { name, tool, input = {}, inputs = [] }) {
  const skills = `${apiUrl()}/tenants/${tenantId}/skills`
  const created = await api.post(skills, {
    headers,
    data: {
      name,
      purpose: 'E2E',
      definition: { inputs, steps: [{ id: 'act', kind: 'tool', title: name, tool, input }] },
    },
  })
  expect(created.ok(), `skill create failed: ${await created.text()}`).toBeTruthy()
  const skill = await created.json()
  const published = await api.post(`${skills}/${skill.id}/versions/${skill.draft.version}/publish`, {
    headers,
    data: {},
  })
  expect(published.ok(), `publish failed: ${await published.text()}`).toBeTruthy()
  return skill.id
}
