import { getPage } from '../pages.js'

export function listWebhookEvents(tenantId, page) {
  return getPage(`/tenants/${tenantId}/webhooks/events`, page)
}
