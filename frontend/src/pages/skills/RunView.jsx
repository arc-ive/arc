import { Link, useParams } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { resumeAgentRun } from '../../api/endpoints/agent.js'
import { resumeRun } from '../../api/endpoints/skills.js'
import { queryKeys } from '../../api/queryKeys.js'
import { errorMessage } from '../../api/errors.js'
import { useAuth } from '../../auth/useAuth.js'
import { useCapabilities } from '../../auth/capabilities.js'
import { PERMISSIONS } from '../../auth/permissions.js'
import { Section } from '../../components/layout/Section.jsx'
import { Badge } from '../../components/ui/Badge.jsx'
import { Button } from '../../components/ui/Button.jsx'
import { InlineError } from '../../components/ui/InlineError.jsx'
import { runFailureReason } from '../../lib/agentRuns.js'
import { STEP_KINDS, humanize } from '../../lib/skillWords.js'
import { RunBadge } from './badges.jsx'
import { Quotes } from './sources.jsx'
import { useDocumentTitles } from './useDocumentTitles.js'

const STEP_STATUS = {
  done: ['success', 'Done'],
  skipped: ['neutral', 'Skipped'],
  refused: ['neutral', 'Said no'],
  waiting: ['warning', 'Waiting'],
  failed: ['danger', 'Failed'],
  pending: ['neutral', 'Not reached'],
}

// As it was used: an id like order_1042 or a number is not rewritten for reading.
function showValue(value) {
  if (typeof value === 'boolean') return value ? 'yes' : 'no'
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}

function Values({ title, values }) {
  const entries = Object.entries(values ?? {})
  if (!entries.length) return null
  return (
    <Section title={title}>
      <dl className="border-t border-line">
        {entries.map(([name, value]) => (
          <div key={name} className="flex flex-wrap gap-x-4 border-b border-line py-2 text-[14px]">
            <dt className="text-fg-muted">{humanize(name)}</dt>
            <dd className="min-w-0 break-words text-fg">
              {showValue(value)}
            </dd>
          </div>
        ))}
      </dl>
    </Section>
  )
}

/** One run: how it ended, what each step did, and how to continue after an approval. */
export function RunView({ run }) {
  const { tenantId } = useParams()
  const { principal } = useAuth()
  const { can } = useCapabilities()
  const queryClient = useQueryClient()
  const titles = useDocumentTitles(run.steps.flatMap((s) => s.sources.map((x) => x.document_id)))
  const mine = run.started_by === principal?.sub
  const byAgent = Boolean(run.agent_run_id)
  const mayContinue = can(byAgent ? PERMISSIONS.AGENT_EXECUTE : PERMISSIONS.SKILL_EXECUTE)
  const waiting = run.status === 'approval_required'

  const resume = useMutation({
    mutationFn: () =>
      byAgent ? resumeAgentRun(tenantId, run.agent_run_id) : resumeRun(tenantId, run.id),
    onSuccess: (next) => {
      // The agent answers with its own run, so this one is read again.
      if (byAgent) queryClient.invalidateQueries({ queryKey: queryKeys.skillRun(tenantId, run.id) })
      else queryClient.setQueryData(queryKeys.skillRun(tenantId, run.id), next)
      queryClient.invalidateQueries({ queryKey: queryKeys.skillRuns(tenantId, run.skill_id) })
      queryClient.invalidateQueries({ queryKey: queryKeys.approvals(tenantId) })
    },
  })

  const reason = run.reason || runFailureReason(run.error_kind)

  return (
    <div className="flex flex-col gap-5">
      <div role="status">
        <RunBadge status={run.status} />
        {reason && <p className="mt-2 text-[15px] leading-relaxed break-words text-fg">{reason}</p>}
      </div>

      {waiting && (
        <div className="flex flex-col items-start gap-3 border-l-2 border-warning pl-3">
          <p className="text-[13.5px] text-fg-subtle">
            The run waits for a decision on the{' '}
            <Link
              to={`/app/t/${encodeURIComponent(tenantId)}/approvals`}
              className="rounded underline underline-offset-2 focus-visible:outline-2 focus-visible:outline-indigo-400"
            >
              Approvals page
            </Link>
            . {mine ? 'Continue once it is decided.' : 'Only the person who started it can continue it.'}
          </p>
          {mine && mayContinue && (
            <Button onClick={() => resume.mutate()} isLoading={resume.isPending}>
              Continue
            </Button>
          )}
          {resume.data?.status === 'needs_input' && (
            <p role="status" className="text-[13.5px] text-fg">
              The agent has a question.{' '}
              <Link
                to={`/app/t/${encodeURIComponent(tenantId)}/agents`}
                state={{ run: resume.data }}
                className="underline underline-offset-2"
              >
                Answer it
              </Link>
            </p>
          )}
          {resume.isError && <InlineError>{errorMessage(resume.error)}</InlineError>}
        </div>
      )}

      <Values title="Values used" values={run.inputs} />
      <Values title="Result" values={run.outputs} />

      <ol className="border-t border-line">
        {run.steps.map((step, i) => {
          const [variant, label] = STEP_STATUS[step.status] ?? ['neutral', step.status]
          return (
            <li key={step.id} className="border-b border-line py-3.5">
              <div className="flex flex-wrap items-center gap-2">
                <span className="type-data text-fg-muted tabular-nums">{i + 1}</span>
                <span className="min-w-0 text-[14px] font-medium break-words text-fg">
                  {step.title}
                </span>
                <Badge size="sm">{STEP_KINDS[step.kind] ?? step.kind}</Badge>
                <Badge size="sm" variant={variant}>
                  {label}
                </Badge>
              </div>
              {(step.detail || step.error_kind) && (
                <p className="mt-1.5 text-[13.5px] leading-relaxed break-words text-fg-subtle">
                  {step.detail || runFailureReason(step.error_kind)}
                </p>
              )}
              {step.sources.length > 0 && (
                <details className="mt-1.5">
                  <summary className="cursor-pointer text-[12.5px] text-fg-muted">
                    Where this rule comes from
                  </summary>
                  <div className="mt-2">
                    <Quotes sources={step.sources} titles={titles} />
                  </div>
                </details>
              )}
            </li>
          )
        })}
      </ol>
    </div>
  )
}
