import { useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { resumeAgentRun } from '../../api/endpoints/agent.js'
import { queryKeys } from '../../api/queryKeys.js'
import { errorMessage } from '../../api/errors.js'
import { Button } from '../../components/ui/Button.jsx'
import { InlineError } from '../../components/ui/InlineError.jsx'
import { Textarea } from '../../components/ui/Textarea.jsx'
import { runFailureReason } from '../../lib/agentRuns.js'
import { answerText, toRunInputs } from '../../lib/skillForm.js'
import { humanize } from '../../lib/skillWords.js'
import { InputField } from '../skills/RunForm.jsx'
import { StatusBadge } from './AgentStatusBadge.jsx'

const LINK =
  'rounded underline underline-offset-2 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-400'

/** The agent's question, answered in fields for the inputs it names, else in one line. */
function Question({ run, onAnswer, mutation }) {
  const missing = run.missing_inputs ?? []
  const [values, setValues] = useState({})
  const [text, setText] = useState('')
  const [errors, setErrors] = useState({})

  const submit = (event) => {
    event.preventDefault()
    if (!missing.length) {
      if (text.trim()) onAnswer(text.trim())
      return
    }
    const result = toRunInputs(missing, values)
    setErrors(result.errors)
    const answer = answerText(missing, result.inputs)
    if (!Object.keys(result.errors).length && answer) onAnswer(answer)
  }

  return (
    <form onSubmit={submit} noValidate className="mt-3 flex flex-col gap-3">
      <p className="text-[15px] leading-relaxed break-words text-fg">{run.question}</p>
      {missing.length ? (
        missing.map((input) => (
          <InputField
            key={input.name}
            input={input}
            value={values[input.name]}
            error={errors[input.name]}
            onChange={(value) => {
              setValues({ ...values, [input.name]: value })
              setErrors({ ...errors, [input.name]: undefined })
            }}
          />
        ))
      ) : (
        <Textarea label="Your answer" rows={2} maxLength={2000} value={text} onChange={(e) => setText(e.target.value)} />
      )}
      <p className="text-xs text-fg-muted">
        The question is not saved. If you reload this page, start the goal again.
      </p>
      <Button type="submit" className="self-start" isLoading={mutation.isPending} loadingText="Sending…">
        Answer
      </Button>
    </form>
  )
}

/** Where one agent run stands, and what the person can do next. */
export function AgentResult({ run, onChange }) {
  const { tenantId } = useParams()
  const queryClient = useQueryClient()
  const base = `/app/t/${encodeURIComponent(tenantId)}`
  const mutation = useMutation({
    mutationFn: (answer) => resumeAgentRun(tenantId, run.id, answer),
    onSuccess: (next) => {
      onChange(next)
      queryClient.invalidateQueries({ queryKey: queryKeys.agentRuns(tenantId) })
    },
  })
  const reason =
    run.reason || (run.status === 'refused' ? null : runFailureReason(run.error_kind))

  return (
    <div className="mt-3 rounded-lg border border-line/80 bg-surface p-3">
      <div role="status" className="flex flex-wrap items-center gap-2">
        <span className="text-[13px] text-fg-subtle">Run started</span>
        <StatusBadge status={run.status} />
      </div>
      {reason && <p className="mt-2 text-[14px] leading-relaxed break-words text-fg">{reason}</p>}

      {run.status === 'needs_input' && (
        // Keyed, so a follow-up question starts with empty fields.
        <Question key={run.question} run={run} mutation={mutation} onAnswer={mutation.mutate} />
      )}
      {run.status === 'approval_required' && (
        <div className="mt-3 flex flex-col items-start gap-2 border-l-2 border-warning pl-3">
          <p className="text-[13.5px] text-fg-subtle">
            Waiting for a decision on the{' '}
            <Link to={`${base}/approvals`} className={LINK}>
              Approvals page
            </Link>
            . Continue once it is decided.
          </p>
          <Button onClick={() => mutation.mutate()} isLoading={mutation.isPending}>
            Continue
          </Button>
        </div>
      )}
      {mutation.isError && <InlineError className="mt-3">{errorMessage(mutation.error)}</InlineError>}

      {run.steps?.length > 0 ? (
        <ol className="mt-3 border-t border-line">
          {run.steps.map((step, i) => (
            <li key={step.run_id ?? i} className="border-b border-line py-3 text-[13.5px]">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium break-words text-fg">
                  {step.skill_name ?? step.skill_id}
                </span>
                <StatusBadge status={step.status} />
                {step.run_id && (
                  <Link to={`${base}/runs/${encodeURIComponent(step.run_id)}`} className={LINK}>
                    See each step
                  </Link>
                )}
              </div>
              {step.reason && <p className="mt-1 break-words text-fg-subtle">{step.reason}</p>}
              {Object.entries(step.outputs ?? {}).map(([name, value]) => (
                <p key={name} className="break-words text-fg-subtle">
                  {humanize(name)}: {typeof value === 'object' ? JSON.stringify(value) : String(value)}
                </p>
              ))}
            </li>
          ))}
        </ol>
      ) : (
        <p className="mt-3 text-[13px] text-fg-muted">No steps were executed for this run.</p>
      )}
    </div>
  )
}
