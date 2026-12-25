import { Link, useParams } from 'react-router-dom'
import { listRuns, listSkillVersions } from '../../api/endpoints/skills.js'
import { queryKeys } from '../../api/queryKeys.js'
import { errorMessage } from '../../api/errors.js'
import { useAuth } from '../../auth/useAuth.js'
import { Section } from '../../components/layout/Section.jsx'
import { ErrorState } from '../../components/ui/ErrorState.jsx'
import { LoadMore } from '../../components/ui/LoadMore.jsx'
import { SkeletonText } from '../../components/ui/Skeleton.jsx'
import { formatDateTime } from '../../lib/format.js'
import { humanize } from '../../lib/skillWords.js'
import { usePagedList } from '../../lib/usePagedList.js'
import { RunBadge } from './badges.jsx'

function Listing({ list, empty, children }) {
  if (list.isPending) return <SkeletonText lines={2} />
  if (list.isError) {
    return (
      <ErrorState
        className="py-6"
        message={errorMessage(list.error)}
        onRetry={() => list.refetch()}
        error={list.error}
      />
    )
  }
  if (!list.data.length) return <p className="text-[13px] text-fg-muted">{empty}</p>
  return (
    <>
      <ul className="border-t border-line">{list.data.map(children)}</ul>
      <LoadMore list={list} />
    </>
  )
}

export function RecentRuns({ skillId }) {
  const { tenantId } = useParams()
  const list = usePagedList({
    queryKey: queryKeys.skillRuns(tenantId, skillId),
    queryFn: (page) => listRuns(tenantId, { ...page, skillId }),
  })
  return (
    <Section title="Recent runs">
      <Listing list={list} empty="This procedure has not been run.">
        {(run) => (
          <li key={run.id} className="border-b border-line">
            <Link
              to={`/app/t/${encodeURIComponent(tenantId)}/runs/${encodeURIComponent(run.id)}`}
              className="flex flex-wrap items-center gap-x-4 gap-y-1 py-3 hover:bg-surface-sunk/70 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-primary"
            >
              <RunBadge status={run.status} />
              <span className="text-[13px] text-fg-muted">
                {formatDateTime(run.started_at)} · version {run.version}
              </span>
              {run.reason && (
                <span className="min-w-0 basis-full text-[13px] break-words text-fg-subtle">
                  {run.reason}
                </span>
              )}
            </Link>
          </li>
        )}
      </Listing>
    </Section>
  )
}

export function VersionHistory({ skillId }) {
  const { tenantId } = useParams()
  const { principal } = useAuth()
  // Versions are keyed by number, and the paged list keys entries by id or name.
  const list = usePagedList({
    queryKey: queryKeys.skillVersions(tenantId, skillId),
    queryFn: async (page) => {
      const result = await listSkillVersions(tenantId, skillId, page)
      return { ...result, items: result.items.map((v) => ({ ...v, id: v.version })) }
    },
  })
  const who = (user) => (user === principal?.sub ? 'you' : user)
  return (
    <Section title="Version history">
      <Listing list={list} empty="No versions yet.">
        {(v) => (
          <li key={v.version} className="border-b border-line py-3 text-[13px] break-words">
            <p className="text-fg">
              Version {v.version} · {humanize(v.status)}
            </p>
            <p className="text-fg-muted">
              {v.origin === 'extracted' ? 'Drafted from documents' : 'Written'} by{' '}
              {who(v.created_by)}, {formatDateTime(v.created_at)}
              {v.reviewed_at && `. Reviewed by ${who(v.reviewed_by)}, ${formatDateTime(v.reviewed_at)}`}
            </p>
            {v.note && <p className="mt-1 text-fg-subtle">Note: {v.note}</p>}
          </li>
        )}
      </Listing>
    </Section>
  )
}
