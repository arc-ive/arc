import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { getDocumentVersion, listDocumentVersions } from '../../api/endpoints/knowledge.js'
import { queryKeys } from '../../api/queryKeys.js'
import { errorMessage } from '../../api/errors.js'
import { Section } from '../../components/layout/Section.jsx'
import { Button } from '../../components/ui/Button.jsx'
import { InlineError } from '../../components/ui/InlineError.jsx'
import { SkeletonText } from '../../components/ui/Skeleton.jsx'
import { formatDateTime } from '../../lib/format.js'

/** Earlier texts of a document, so a quote from before a change can still be checked. */
export function DocumentVersions({ tenantId, documentId, current }) {
  const [chosen, setChosen] = useState(null)
  const key = queryKeys.documentVersions(tenantId, documentId)
  // shortcut: the newest 100 versions, add paging if a document is ever changed more often.
  const list = useQuery({
    queryKey: [...key, current],
    queryFn: () => listDocumentVersions(tenantId, documentId),
  })
  const text = useQuery({
    queryKey: [...key, 'text', chosen],
    queryFn: () => getDocumentVersion(tenantId, documentId, chosen),
    enabled: chosen !== null,
  })
  const older = (list.data?.items ?? []).filter((v) => v.version !== current)

  return (
    <Section title="Earlier versions" className="mt-14">
      {list.isPending && <SkeletonText lines={2} />}
      {list.isError && <InlineError>{errorMessage(list.error)}</InlineError>}
      <ul className="border-t border-line">
        {older.map((v) => (
          <li key={v.version} className="border-b border-line py-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-[13.5px] text-fg-subtle">
                Version {v.version}, {formatDateTime(v.changed_at)}
              </span>
              <Button
                variant="ghost"
                size="sm"
                aria-expanded={chosen === v.version}
                onClick={() => setChosen(chosen === v.version ? null : v.version)}
              >
                {chosen === v.version ? 'Hide text' : `Read version ${v.version}`}
              </Button>
            </div>
            {chosen === v.version && (
              <div className="mt-2 rounded-lg bg-surface-sunk p-3">
                {text.isPending && <SkeletonText lines={4} />}
                {text.isError && <InlineError>{errorMessage(text.error)}</InlineError>}
                {text.data && (
                  <p className="font-mono text-[13px] leading-relaxed break-words whitespace-pre-wrap text-fg-subtle">
                    {text.data.content}
                  </p>
                )}
              </div>
            )}
          </li>
        ))}
      </ul>
    </Section>
  )
}
