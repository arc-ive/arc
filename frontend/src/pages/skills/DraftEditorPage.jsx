import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ArrowDown, ArrowUp, Trash2 } from 'lucide-react'
import { createSkill, getSkill, saveDraft } from '../../api/endpoints/skills.js'
import { getAll } from '../../api/pages.js'
import { queryKeys } from '../../api/queryKeys.js'
import { STALLED_MESSAGE, isQueryFailed, isQueryLoading } from '../../api/queryState.js'
import { errorMessage } from '../../api/errors.js'
import { Section } from '../../components/layout/Section.jsx'
import { Badge } from '../../components/ui/Badge.jsx'
import { Button } from '../../components/ui/Button.jsx'
import { ErrorState } from '../../components/ui/ErrorState.jsx'
import { IconButton } from '../../components/ui/IconButton.jsx'
import { InlineError } from '../../components/ui/InlineError.jsx'
import { Input } from '../../components/ui/Input.jsx'
import { PageHeader } from '../../components/ui/PageHeader.jsx'
import { SkeletonText } from '../../components/ui/Skeleton.jsx'
import { Textarea } from '../../components/ui/Textarea.jsx'
import { fromEditable, readableErrors, toDefinition, toEditable } from '../../lib/skillForm.js'
import { STEP_KINDS, describeCondition, humanize } from '../../lib/skillWords.js'
import { InputsEditor } from './InputsEditor.jsx'
import { StepFields } from './StepFields.jsx'

const BLANK = {
  check: { require: [], otherwise: '' },
  decide: { cases: [{ when: [], value: '' }], default: '' },
  tool: { tool: '', input: {} },
  approval: { message: '' },
}

function newStep(kind, steps) {
  let n = steps.length + 1
  while (steps.some((step) => step.id === `step_${n}`)) n += 1
  return { id: `step_${n}`, kind, title: '', when: [], sources: [], ...structuredClone(BLANK[kind]) }
}

function Editor({ skillId, initial, tools, back }) {
  const { tenantId } = useParams()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [name, setName] = useState(initial.name)
  const [purpose, setPurpose] = useState(initial.purpose)
  const [definition, setDefinition] = useState(() => toEditable(initial.definition))
  const [added, setAdded] = useState(null)
  const moved = useRef(null)
  const errorRef = useRef(null)

  const mutation = useMutation({
    mutationFn: () => {
      const body = {
        name: name.trim(),
        purpose: purpose.trim(),
        definition: toDefinition(fromEditable(definition), tools),
      }
      return skillId ? saveDraft(tenantId, skillId, body) : createSkill(tenantId, body)
    },
    onSuccess: (skill) => {
      queryClient.setQueryData(queryKeys.skill(tenantId, skill.id), skill)
      queryClient.invalidateQueries({ queryKey: queryKeys.skills(tenantId) })
      navigate(`/app/t/${encodeURIComponent(tenantId)}/skills/${encodeURIComponent(skill.id)}`)
    },
  })

  useEffect(() => {
    if (mutation.isError) errorRef.current?.focus()
  }, [mutation.isError, mutation.failureReason])

  // Moving a step moves its DOM node, which drops focus; put it back on the same button.
  useEffect(() => {
    if (!moved.current) return
    const [id, direction] = moved.current
    moved.current = null
    const button = document.getElementById(`${id}-${direction}`)
    const other = document.getElementById(`${id}-${direction === 'up' ? 'down' : 'up'}`)
    ;(button?.disabled ? other : button)?.focus()
  })

  const { steps } = definition
  const setSteps = (next) => setDefinition({ ...definition, steps: next })
  const move = (i, by) => {
    const next = [...steps]
    ;[next[i], next[i + by]] = [next[i + by], next[i]]
    setSteps(next)
    moved.current = [steps[i].id, by < 0 ? 'up' : 'down']
  }
  const add = (kind) => {
    const step = newStep(kind, steps)
    setSteps([...steps, step])
    setAdded(step.id)
  }
  const outputs = Object.entries(definition.outputs)

  return (
    <form
      noValidate
      onSubmit={(event) => {
        event.preventDefault()
        mutation.mutate()
      }}
      className="flex flex-col gap-8"
    >
      {mutation.isError && (
        <div ref={errorRef} tabIndex={-1}>
          <InlineError>
            The draft was not saved.
            <ul className="mt-1 list-disc pl-5">
              {readableErrors(mutation.error, definition).map((text) => (
                <li key={text}>{text}</li>
              ))}
            </ul>
          </InlineError>
        </div>
      )}
      <div className="flex flex-col gap-4">
        <Input label="Name" required maxLength={255} value={name} onChange={(e) => setName(e.target.value)} />
        <Textarea
          label="What it is for"
          required
          rows={2}
          maxLength={2000}
          value={purpose}
          onChange={(e) => setPurpose(e.target.value)}
        />
      </div>

      <Section title="Inputs" description="What a person fills in to run it.">
        <InputsEditor definition={definition} onChange={setDefinition} />
      </Section>

      <Section title="Steps" description="They run in this order.">
        <ol className="flex flex-col gap-4">
          {steps.map((step, i) => (
            <li key={step.id} className="rounded-lg border border-line p-4">
              <div className="mb-3 flex items-center justify-between gap-2">
                <span className="flex items-center gap-2 text-[13px] text-fg-muted">
                  Step {i + 1} <Badge size="sm">{STEP_KINDS[step.kind]}</Badge>
                </span>
                <span className="flex gap-1">
                  <IconButton id={`${step.id}-up`} label={`Move step ${i + 1} up`} size="sm" className="disabled:opacity-30" disabled={i === 0} onClick={() => move(i, -1)}>
                    <ArrowUp className="size-4" />
                  </IconButton>
                  <IconButton id={`${step.id}-down`} label={`Move step ${i + 1} down`} size="sm" className="disabled:opacity-30" disabled={i === steps.length - 1} onClick={() => move(i, 1)}>
                    <ArrowDown className="size-4" />
                  </IconButton>
                  <IconButton label={`Remove step ${i + 1}`} size="sm" onClick={() => setSteps(steps.filter((_, n) => n !== i))}>
                    <Trash2 className="size-4" />
                  </IconButton>
                </span>
              </div>
              <div className="flex flex-col gap-4">
                <Input
                  label="Title"
                  required
                  maxLength={200}
                  autoFocus={added === step.id}
                  value={step.title}
                  onChange={(e) => setSteps(steps.map((s, n) => (n === i ? { ...s, title: e.target.value } : s)))}
                />
                <StepFields
                  step={step}
                  update={(change) => setSteps(steps.map((s, n) => (n === i ? { ...s, ...change } : s)))}
                  definition={definition}
                  index={i}
                  tools={tools}
                />
              </div>
            </li>
          ))}
        </ol>
        <div className="mt-4 flex flex-wrap gap-2">
          {Object.entries(STEP_KINDS).map(([kind, label]) => (
            <Button key={kind} variant="secondary" size="sm" onClick={() => add(kind)} disabled={steps.length >= 30}>
              Add {label.toLowerCase()} step
            </Button>
          ))}
        </div>
      </Section>

      {outputs.length > 0 && (
        <Section title="Returns">
          <div className="flex flex-col gap-3">
            {outputs.map(([key, text]) => (
              <div key={key} className="flex items-end gap-2">
                <Input
                  className="min-w-0 flex-1"
                  label={humanize(key)}
                  value={text}
                  onChange={(e) =>
                    setDefinition({ ...definition, outputs: { ...definition.outputs, [key]: e.target.value } })
                  }
                />
                <Button
                  variant="ghost"
                  size="sm"
                  aria-label={`Remove output ${humanize(key)}`}
                  onClick={() => {
                    const { [key]: _removed, ...rest } = definition.outputs
                    setDefinition({ ...definition, outputs: rest })
                  }}
                >
                  Remove
                </Button>
              </div>
            ))}
          </div>
        </Section>
      )}
      {definition.verify.length > 0 && (
        <Section title="Checked at the end">
          <ul className="flex flex-col gap-2">
            {definition.verify.map((condition, i) => (
              <li key={i} className="flex flex-wrap items-center gap-3 text-[14px] text-fg-subtle">
                {describeCondition(condition, definition)}
                <Button
                  variant="ghost"
                  size="sm"
                  aria-label={`Remove final check ${i + 1}`}
                  onClick={() =>
                    setDefinition({ ...definition, verify: definition.verify.filter((_, n) => n !== i) })
                  }
                >
                  Remove
                </Button>
              </li>
            ))}
          </ul>
        </Section>
      )}

      <div className="flex flex-wrap items-center justify-end gap-2 border-t border-line pt-5">
        <Button variant="secondary" onClick={() => navigate(back)}>
          Cancel
        </Button>
        <Button
          type="submit"
          isLoading={mutation.isPending}
          loadingText="Saving…"
          disabled={!name.trim() || !purpose.trim() || !steps.length}
        >
          Save draft
        </Button>
      </div>
    </form>
  )
}

/** A form over a skill definition, for a new procedure and for a draft. */
export function DraftEditorPage() {
  const { tenantId, skillId } = useParams()
  const skills = `/app/t/${encodeURIComponent(tenantId)}/skills`
  const back = skillId ? `${skills}/${encodeURIComponent(skillId)}` : skills
  const skill = useQuery({
    queryKey: queryKeys.skill(tenantId, skillId),
    queryFn: () => getSkill(tenantId, skillId),
    enabled: Boolean(skillId),
    // A refetch must not replace what is being typed.
    refetchOnWindowFocus: false,
  })
  const tools = useQuery({
    queryKey: queryKeys.tools(tenantId),
    queryFn: () => getAll(`/tenants/${encodeURIComponent(tenantId)}/tools`),
  })

  const data = skill.data
  const current = data?.draft ?? data?.published
  const initial = !skillId
    ? { name: '', purpose: '', definition: {} }
    : data && {
        name: data.draft?.name || data.name,
        purpose: data.draft?.purpose || data.purpose,
        definition: current?.definition ?? {},
      }

  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-6">
      <Link to={back} className="w-fit rounded text-[13px] text-fg-muted underline underline-offset-2 hover:text-fg focus-visible:outline-2 focus-visible:outline-indigo-400">
        {skillId ? 'Back to the procedure' : 'Back to skills'}
      </Link>
      <PageHeader
        title={skillId ? 'Edit draft' : 'Write a procedure'}
        description="Saving makes a draft. It runs only after it is published."
      />
      {tools.isError && (
        <InlineError>Tools could not be loaded, so tool steps cannot be edited. {errorMessage(tools.error)}</InlineError>
      )}
      {skillId && isQueryFailed(skill) && (
        <ErrorState
          title="Could not load this procedure"
          message={skill.error ? errorMessage(skill.error) : STALLED_MESSAGE}
          onRetry={() => skill.refetch()}
          error={skill.error}
        />
      )}
      {(isQueryLoading(tools) || (skillId && isQueryLoading(skill))) && <SkeletonText lines={8} />}
      {initial && !isQueryLoading(tools) && (
        <Editor key={skillId ?? 'new'} skillId={skillId} initial={initial} tools={tools.data ?? []} back={back} />
      )}
    </div>
  )
}
