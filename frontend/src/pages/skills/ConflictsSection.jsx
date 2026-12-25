import { useState } from 'react'
import { useParams } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { listConflicts, resolveConflict } from '../../api/endpoints/skills.js'
import { queryKeys } from '../../api/queryKeys.js'
import { errorMessage } from '../../api/errors.js'
import { useCapabilities } from '../../auth/capabilities.js'
import { PERMISSIONS } from '../../auth/permissions.js'
import { Section } from '../../components/layout/Section.jsx'
import { Badge } from '../../components/ui/Badge.jsx'
import { Button } from '../../components/ui/Button.jsx'
import { ErrorState } from '../../components/ui/ErrorState.jsx'
import { formatDateTime } from '../../lib/format.js'
import { usePagedList } from '../../lib/usePagedList.js'
import { NoteDialog } from './NoteDialog.jsx'
import { Quotes } from './sources.jsx'
import { useDocumentTitles } from './useDocumentTitles.js'

function Conflict({ conflict, titles, onResolve }) {
  const open = conflict.status === 'open'
  return (
    <li className="border-b border-line py-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h3 className="text-[15px] font-semibold break-words text-fg">{conflict.topic}</h3>
          <Badge size="sm" variant={open ? 'warning' : 'neutral'}>
            {open ? 'Documents disagree' : 'Resolved'}
          </Badge>
        </div>
        {open && onResolve && (
          <Button size="sm" variant="secondary" onClick={() => onResolve(conflict)}>
            Resolve
          </Button>
        )}
      </div>
      <div className="mt-3 grid gap-4 md:grid-cols-2">
        {conflict.sides.map((side, i) => (
          <div key={i} className="min-w-0">
            <Quotes sources={[side]} titles={{ [side.document_id]: side.title || titles[side.document_id] }} />
          </div>
        ))}
      </div>
      {!open && conflict.note && (
        <p className="mt-3 text-[13.5px] break-words text-fg-subtle">
          <span className="font-medium text-fg">Decision: </span>
          {conflict.note}
          {conflict.resolved_at && (
            <span className="text-fg-muted"> ({formatDateTime(conflict.resolved_at)})</span>
          )}
        </p>
      )}
    </li>
  )
}

/** Where two documents say different things: both sides, and what a person decided. */
export function ConflictsSection() {
  const { tenantId } = useParams()
  const { can } = useCapabilities()
  const queryClient = useQueryClient()
  const [target, setTarget] = useState(null)
  const list = usePagedList({
    queryKey: queryKeys.skillConflicts(tenantId),
    queryFn: (page) => listConflicts(tenantId, page),
    loadAll: true,
  })
  const titles = useDocumentTitles(
    (list.data ?? []).flatMap((c) => c.sides.filter((s) => !s.title).map((s) => s.document_id)),
  )
  const mutation = useMutation({
    mutationFn: (note) => resolveConflict(tenantId, target.id, note),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.skillConflicts(tenantId) }),
  })

  if (list.isError) {
    return (
      <ErrorState
        title="Could not load conflicts"
        message={errorMessage(list.error)}
        onRetry={() => list.refetch()}
        error={list.error}
      />
    )
  }
  const conflicts = list.data ?? []
  if (!conflicts.length) return null
  const open = conflicts.filter((c) => c.status === 'open')
  const resolved = conflicts.filter((c) => c.status !== 'open')
  const onResolve = can(PERMISSIONS.SKILL_UPDATE)
    ? (conflict) => {
        mutation.reset()
        setTarget(conflict)
      }
    : null

  return (
    <>
      {open.length > 0 && (
        <Section title={`Open conflicts · ${open.length}`}>
          <ul className="border-t border-line">
            {open.map((c) => (
              <Conflict key={c.id} conflict={c} titles={titles} onResolve={onResolve} />
            ))}
          </ul>
        </Section>
      )}
      {resolved.length > 0 && (
        <details className="order-last">
          <summary className="type-label cursor-pointer text-fg-muted">
            Resolved conflicts · {resolved.length}
          </summary>
          <ul className="mt-3 border-t border-line">
            {resolved.map((c) => (
              <Conflict key={c.id} conflict={c} titles={titles} />
            ))}
          </ul>
        </details>
      )}
      {target && (
        <NoteDialog
          title="Resolve conflict"
          description={target.topic}
          noteLabel="What applies"
          noteRequired
          confirm="Resolve"
          mutation={mutation}
          onClose={() => setTarget(null)}
        />
      )}
    </>
  )
}
