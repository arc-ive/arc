import client from '../client.js'
import { getAll, getPage } from '../pages.js'

// Complete, not paged: these back the membership check and the switcher.
export function getUserTenants(userId) {
  return getAll(`/users/${encodeURIComponent(userId)}/tenants`)
}

export function getPlatformTenants() {
  return getAll('/platform/tenants')
}

export function getPlatformTenantsPage(page) {
  return getPage('/platform/tenants', page)
}

export async function getTenant(tenantId) {
  const { data } = await client.get(`/tenants/${encodeURIComponent(tenantId)}`)
  return data
}

export async function createTenant(payload) {
  const { data } = await client.post('/tenants', payload)
  return data
}

export async function setTenantStatus(tenantId, status) {
  const { data } = await client.post(`/tenants/${encodeURIComponent(tenantId)}/status`, {
    status,
  })
  return data
}

export async function updateTenant(tenantId, payload) {
  const { data } = await client.put(`/tenants/${encodeURIComponent(tenantId)}`, payload)
  return data
}