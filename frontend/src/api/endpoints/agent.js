import client from '../client.js'
import { getPage } from '../pages.js'

/**
 * Bounded Agent orchestration (V2-ADR-006).
 *
 * Starting a run requires `agent:execute`; reading run history is served
 * by the observability aggregate and requires `observability:read`. The
 * backend enforces both independently — these wrappers only shape calls.
 */

export async function runAgent(tenantId, { goal }) {
  const response = await client.post(`/agent/runs`, {
    tenant_id: tenantId,
    goal,
  })
  return response.data
}

/** Continue a run after an approval, or with the person's `answer` to its question. */
export async function resumeAgentRun(tenantId, runId, answer) {
  const response = await client.post(`/agent/runs/resume`, {
    tenant_id: tenantId,
    run_id: runId,
    answer,
  })
  return response.data
}

export function listAgentRuns(tenantId, page) {
  return getPage(`/tenants/${encodeURIComponent(tenantId)}/observability/agent-runs`, page)
}

export async function getAgentRun(tenantId, recordId) {
  const response = await client.get(
    `/tenants/${encodeURIComponent(tenantId)}/observability/agent-runs/${encodeURIComponent(recordId)}`,
  )
  return response.data
}
