import client from '../client.js'

/** One background job: status is queued, running, succeeded or failed. */
export async function getJob(tenantId, jobId) {
  const { data } = await client.get(
    `/tenants/${encodeURIComponent(tenantId)}/jobs/${encodeURIComponent(jobId)}`,
  )
  return data
}
