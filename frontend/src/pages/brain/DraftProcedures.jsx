import { useEffect, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { draftFromDocuments } from '../../api/endpoints/skills.js'
import { queryKeys } from '../../api/queryKeys.js'
import { errorMessage } from '../../api/errors.js'
import { Button } from '../../components/ui/Button.jsx'
import { InlineError } from '../../components/ui/InlineError.jsx'
import { documentTitle } from '../../lib/knowledge.js'
import { useJob } from '../../lib/useJob.js'

export const MAX_DOCUMENTS = 20

const LINK =
  'rounded underline underline-offset-2 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-400'

/** What the job made: drafts to review, what could not be saved, and what had not changed. */
function Outcome({ result, documents }) {
  const { tenantId } = useParams()
  const skills = `/app/t/${encodeURIComponent(tenantId)}/skills`
  const title = (id) => {
    const found = documents.find((d) => d.id === id)
    return found ? documentTitle(found) : id
  }
  const { skills: drafts = [], problems = [], unchanged = [], dropped_rules: dropped } = result
  return (
    <div className="flex flex-col gap-3 text-[14px] break-words text-fg-subtle">
      {drafts.length > 0 ? (
        <div>
          <p className="font-medium text-fg">Drafts to review</p>
          <ul className="list-disc pl-5">
            {drafts.map((skill) => (
              <li key={skill.id}>
                <Link to={`${skills}/${encodeURIComponent(skill.id)}`} className={LINK}>
                  {skill.name}
                </Link>
              </li>
            ))}
          </ul>
        </div>
      ) : (
        <p>No drafts were created.</p>
      )}
      {problems.length > 0 && (
        <div>
          <p className="font-medium text-fg">Found but not saved</p>
          <ul className="list-disc pl-5">
            {problems.map((problem, i) => (
              <li key={i}>
                {problem.name}: {problem.reason}
              </li>
            ))}
          </ul>
        </div>
      )}
      {unchanged.length > 0 && (
        <p>Unchanged since the last draft: {unchanged.map(title).join(', ')}.</p>
      )}
      {dropped > 0 && (
        <p>
          {dropped} {dropped === 1 ? 'rule was' : 'rules were'} left out because the exact words
          were not found in the documents.
        </p>
      )}
    </div>
  )
}

/** The bar shown while documents are being chosen, and the result of drafting from them. */
export function DraftProcedures({ selected, documents, onClose }) {
  const { tenantId } = useParams()
  const queryClient = useQueryClient()
  const [jobId, setJobId] = useState(null)
  const mutation = useMutation({
    mutationFn: () => draftFromDocuments(tenantId, selected),
    onSuccess: (data) => setJobId(data.job_id),
  })
  const job = useJob(tenantId, jobId)
  const busy = mutation.isPending || job.processing
  const failure = mutation.isError ? errorMessage(mutation.error) : job.error

  useEffect(() => {
    if (job.status !== 'succeeded') return
    queryClient.invalidateQueries({ queryKey: queryKeys.skills(tenantId) })
    queryClient.invalidateQueries({ queryKey: queryKeys.skillConflicts(tenantId) })
  }, [job.status, queryClient, tenantId])

  return (
    <section
      aria-label="Draft procedures"
      className="sticky bottom-3 z-10 flex max-h-[60vh] flex-col gap-3 overflow-y-auto rounded-lg border border-line-strong bg-raised p-4 shadow-raised"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p role="status" className="text-[14px] text-fg">
          {job.processing
            ? 'Reading the documents. You can leave this page, it carries on.'
            : `${selected.length} of at most ${MAX_DOCUMENTS} documents selected`}
        </p>
        <div className="flex gap-2">
          <Button variant="secondary" size="sm" onClick={onClose}>
            Close
          </Button>
          <Button
            size="sm"
            isLoading={busy}
            loadingText="Drafting…"
            disabled={!selected.length}
            onClick={() => {
              setJobId(null)
              mutation.mutate()
            }}
          >
            Draft procedures
          </Button>
        </div>
      </div>
      {failure && <InlineError>{failure}</InlineError>}
      {job.status === 'succeeded' && job.result && (
        <Outcome result={job.result} documents={documents} />
      )}
    </section>
  )
}
