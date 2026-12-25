import client from '../client.js'
import { getPage } from '../pages.js'

export function listApprovals(tenantId, { status, offset } = {}) {
  return getPage(`/tenants/${encodeURIComponent(tenantId)}/approvals`, {
    offset,
    ...(status && { status }),
  })
}

export async function decideApproval(tenantId, approvalId, decision) {
  const response = await client.post(
    `/tenants/${encodeURIComponent(tenantId)}/approvals/${encodeURIComponent(approvalId)}/decisions`,
    { decision },
  )
  return response.data
}
