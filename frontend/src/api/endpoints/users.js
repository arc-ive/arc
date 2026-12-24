import client from '../client.js'
import { getPage } from '../pages.js'

export async function createUser(payload) {
  const { data } = await client.post('/users', payload)
  return data
}

export function listPlatformUsers(page) {
  return getPage('/platform/users', page)
}

export function getTenantUsers(tenantId, page) {
  return getPage(`/tenants/${encodeURIComponent(tenantId)}/users`, page)
}
