import client from '../client.js'
import { getPage } from '../pages.js'

export function listConnectors(tenantId, page) {
  return getPage(`/tenants/${tenantId}/connectors`, page)
}

export async function createConnector(tenantId, { provider, name, target }) {
  const response = await client.post(`/tenants/${tenantId}/connectors`, {
    provider,
    name,
    target,
  })
  return response.data
}

export async function syncConnector(tenantId, connectorId) {
  const response = await client.post(`/tenants/${tenantId}/connectors/${connectorId}/sync`)
  return response.data
}
