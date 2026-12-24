import client from '../client.js'
import { getPage } from '../pages.js'

export function listTools(tenantId, page) {
  return getPage(`/tenants/${tenantId}/tools`, page)
}

export async function executeTool(tenantId, toolName, input = {}, approvalId = null) {
  // Resuming an approved call sends the approval alone: the server holds
  // the exact approved arguments and re-checks them against the approval
  // digest. Re-sending arguments from the client would be re-asserting
  // what was approved rather than replaying it.
  const body = approvalId ? { approval_id: approvalId } : { input }
  const response = await client.post(
    `/tenants/${tenantId}/tools/${toolName}/execute`,
    body,
  )
  return response.data
}
