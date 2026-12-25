import client from '../client.js'
import { getPage } from '../pages.js'

export function listSkills(tenantId, page) {
  return getPage(`/tenants/${encodeURIComponent(tenantId)}/skills`, page)
}

export async function getSkill(tenantId, skillId) {
  const response = await client.get(
    `/tenants/${encodeURIComponent(tenantId)}/skills/${encodeURIComponent(skillId)}`,
  )
  return response.data
}

export async function createSkill(tenantId, skill) {
  const response = await client.post(
    `/tenants/${encodeURIComponent(tenantId)}/skills`,
    skill,
  )
  return response.data
}

export async function updateSkill(tenantId, skillId, data) {
  const response = await client.put(
    `/tenants/${encodeURIComponent(tenantId)}/skills/${encodeURIComponent(skillId)}`,
    data,
  )
  return response.data
}

export async function deleteSkill(tenantId, skillId) {
  await client.delete(
    `/tenants/${encodeURIComponent(tenantId)}/skills/${encodeURIComponent(skillId)}`,
  )
}

export async function resumeSkill(tenantId, skillId, approvalId) {
  const response = await client.post(
    `/tenants/${encodeURIComponent(tenantId)}/skills/${encodeURIComponent(skillId)}/resume`,
    { approval_id: approvalId },
  )
  return response.data
}

export async function executeSkill(tenantId, skillId, body) {
  const response = await client.post(
    `/tenants/${encodeURIComponent(tenantId)}/skills/${encodeURIComponent(skillId)}/execute`,
    body,
  )
  return response.data
}
