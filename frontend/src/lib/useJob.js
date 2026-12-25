import { useQuery } from '@tanstack/react-query'
import { getJob } from '../api/endpoints/jobs.js'
import { queryKeys } from '../api/queryKeys.js'
import { errorMessage } from '../api/errors.js'

const FINISHED = ['succeeded', 'failed']

/** Follows one background job until it ends. */
export function useJob(tenantId, jobId) {
  const job = useQuery({
    queryKey: queryKeys.job(tenantId, jobId),
    queryFn: () => getJob(tenantId, jobId),
    enabled: Boolean(jobId),
    refetchInterval: (query) => (FINISHED.includes(query.state.data?.status) ? false : 1000),
  })
  const status = job.data?.status
  return {
    status,
    result: job.data?.result,
    processing: Boolean(jobId) && !job.isError && !FINISHED.includes(status),
    error: status === 'failed' ? job.data.error : job.isError ? errorMessage(job.error) : null,
  }
}
