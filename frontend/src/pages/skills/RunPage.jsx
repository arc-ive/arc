import { Link, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { getRun } from '../../api/endpoints/skills.js'
import { queryKeys } from '../../api/queryKeys.js'
import { STALLED_MESSAGE, isQueryFailed, isQueryLoading } from '../../api/queryState.js'
import { errorMessage } from '../../api/errors.js'
import { useCapabilities } from '../../auth/capabilities.js'
import { PERMISSIONS } from '../../auth/permissions.js'
import { ErrorState } from '../../components/ui/ErrorState.jsx'
import { PageHeader } from '../../components/ui/PageHeader.jsx'
import { SkeletonText } from '../../components/ui/Skeleton.jsx'
import { formatDateTime } from '../../lib/format.js'
import { RunView } from './RunView.jsx'

export function RunPage() {
  const { tenantId, runId } = useParams()
  const { can } = useCapabilities()
  const query = useQuery({
    queryKey: queryKeys.skillRun(tenantId, runId),
    queryFn: () => getRun(tenantId, runId),
  })
  const run = query.data

  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-6">
      <PageHeader
        title={run?.skill_name ?? 'Run'}
        description={run && `Version ${run.version}, started ${formatDateTime(run.started_at)}`}
      />
      {run && can(PERMISSIONS.SKILL_READ) && (
        <Link
          to={`/app/t/${encodeURIComponent(tenantId)}/skills/${encodeURIComponent(run.skill_id)}`}
          className="w-fit rounded text-[13px] text-fg-muted underline underline-offset-2 hover:text-fg focus-visible:outline-2 focus-visible:outline-indigo-400"
        >
          Back to the procedure
        </Link>
      )}
      {isQueryLoading(query) && <SkeletonText lines={6} />}
      {isQueryFailed(query) && (
        <ErrorState
          title="Could not load this run"
          message={query.error ? errorMessage(query.error) : STALLED_MESSAGE}
          onRetry={() => query.refetch()}
          error={query.error}
        />
      )}
      {run && <RunView run={run} />}
    </div>
  )
}
