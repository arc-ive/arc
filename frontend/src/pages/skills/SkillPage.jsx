import { useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  deleteSkill,
  dismissReview,
  getSkill,
  publishVersion,
  rejectVersion,
  setSkillStatus,
} from '../../api/endpoints/skills.js'
import { queryKeys } from '../../api/queryKeys.js'
import { STALLED_MESSAGE, isQueryFailed, isQueryLoading } from '../../api/queryState.js'
import { errorMessage } from '../../api/errors.js'
import { useCapabilities } from '../../auth/capabilities.js'
import { PERMISSIONS } from '../../auth/permissions.js'
import { Section } from '../../components/layout/Section.jsx'
import { Button } from '../../components/ui/Button.jsx'
import { ErrorState } from '../../components/ui/ErrorState.jsx'
import { InlineError } from '../../components/ui/InlineError.jsx'
import { PageHeader } from '../../components/ui/PageHeader.jsx'
import { SkeletonText } from '../../components/ui/Skeleton.jsx'
import { diffDefinitions } from '../../lib/skillDiff.js'
import {
  INPUT_TYPES,
  describeConditions,
  describeText,
  humanize,
} from '../../lib/skillWords.js'
import { SkillBadges } from './badges.jsx'
import { NoteDialog } from './NoteDialog.jsx'
import { RunForm } from './RunForm.jsx'
import { RecentRuns, VersionHistory } from './SkillHistory.jsx'
import { SkillSteps } from './SkillSteps.jsx'
import { DocumentLink } from './sources.jsx'
import { useDocumentTitles } from './useDocumentTitles.js'

const BACK =
  'w-fit rounded text-[13px] text-fg-muted underline underline-offset-2 hover:text-fg focus-visible:outline-2 focus-visible:outline-indigo-400'

/** What the procedure needs to know, returns and depends on. */
function About({ definition }) {
  const documents = definition.steps.flatMap((s) => (s.sources ?? []).map((x) => x.document_id))
  const titles = useDocumentTitles(documents)
  const tools = [...new Set(definition.steps.filter((s) => s.kind === 'tool').map((s) => s.tool))]
  const outputs = Object.entries(definition.outputs ?? {})
  const list = 'flex flex-col gap-1 text-[14px] break-words text-fg-subtle'
  return (
    <div className="grid gap-6 md:grid-cols-2">
      <Section title="Needs to know">
        <ul className={list}>
          {(definition.inputs ?? []).map((input) => (
            <li key={input.name}>
              {input.label} ({INPUT_TYPES[input.type ?? 'text'].toLowerCase()}
              {input.required === false ? ', optional' : ''})
              {input.choices?.length > 0 && `: ${input.choices.map(humanize).join(', ')}`}
            </li>
          ))}
          {!definition.inputs?.length && <li>Nothing</li>}
        </ul>
      </Section>
      <Section title="Depends on">
        <ul className={list}>
          {tools.map((tool) => (
            <li key={tool}>Tool: {humanize(tool)}</li>
          ))}
          {Object.entries(titles).map(([id, title]) => (
            <li key={id}>
              Document: <DocumentLink documentId={id}>{title}</DocumentLink>
            </li>
          ))}
          {!tools.length && !documents.length && <li>No tools or documents</li>}
        </ul>
      </Section>
      {(outputs.length > 0 || definition.verify?.length > 0) && (
        <Section title="Returns and final checks">
          <ul className={list}>
            {outputs.map(([name, text]) => (
              <li key={name}>
                {humanize(name)}: {describeText(text, definition)}
              </li>
            ))}
            {definition.verify?.length > 0 && (
              <li>Checked at the end: {describeConditions(definition.verify, definition)}</li>
            )}
          </ul>
        </Section>
      )}
      {definition.allowed_roles?.length > 0 && (
        <Section title="Who may run it">
          <p className={list}>{definition.allowed_roles.map(humanize).join(', ')}</p>
        </Section>
      )}
    </div>
  )
}

export function SkillPage() {
  const { tenantId, skillId } = useParams()
  const { can } = useCapabilities()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [action, setAction] = useState(null)
  // The draft that was on screen when the dialog opened: a newer one was never read.
  const [reviewed, setReviewed] = useState(null)
  const skills = `/app/t/${encodeURIComponent(tenantId)}/skills`
  const key = queryKeys.skill(tenantId, skillId)

  const query = useQuery({ queryKey: key, queryFn: () => getSkill(tenantId, skillId) })
  const skill = query.data

  const mutation = useMutation({
    mutationFn: (note) => ACTIONS[action].run(note),
    onSuccess: () => {
      if (action === 'delete') {
        queryClient.removeQueries({ queryKey: key })
        navigate(skills)
      }
      queryClient.invalidateQueries({ queryKey: queryKeys.skills(tenantId) })
    },
    // Someone else may have changed it meanwhile.
    onError: () => queryClient.invalidateQueries({ queryKey: key, exact: true }),
  })
  const status = useMutation({
    mutationFn: (next) => setSkillStatus(tenantId, skillId, next),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.skills(tenantId) }),
  })

  const draft = skill?.draft
  const published = skill?.published
  const ACTIONS = {
    publish: {
      title: 'Publish this draft',
      description: 'It becomes the version that runs.',
      noteLabel: 'Note (optional)',
      confirm: 'Publish',
      run: (note) => publishVersion(tenantId, skillId, reviewed, note),
    },
    reject: {
      title: 'Reject this draft',
      description: 'It will not run. It stays in the history.',
      noteLabel: 'Note (optional)',
      confirm: 'Reject draft',
      variant: 'danger',
      run: (note) => rejectVersion(tenantId, skillId, reviewed, note),
    },
    dismiss: {
      title: 'Dismiss the review flag',
      description: 'The published procedure is still right as it is.',
      noteLabel: 'Note (optional)',
      confirm: 'Dismiss',
      run: (note) => dismissReview(tenantId, skillId, note),
    },
    delete: {
      title: 'Delete this procedure',
      description: 'Its drafts are deleted too. This cannot be undone.',
      confirm: 'Delete',
      variant: 'danger',
      run: () => deleteSkill(tenantId, skillId),
    },
  }
  const open = (name) => {
    mutation.reset()
    setReviewed(draft?.version)
    setAction(name)
  }

  if (isQueryLoading(query)) return <SkeletonText lines={10} />
  if (isQueryFailed(query)) {
    return (
      <div className="flex flex-col gap-6">
        <Link to={skills} className={BACK}>Back to skills</Link>
        <ErrorState
          title="Could not load this procedure"
          message={query.error ? errorMessage(query.error) : STALLED_MESSAGE}
          onRetry={() => query.refetch()}
          error={query.error}
        />
      </div>
    )
  }

  const canPublish = can(PERMISSIONS.SKILL_PUBLISH)
  const problems = draft?.problems ?? []
  const current = draft ?? published
  const definition = current?.definition
  const diff = draft && published && diffDefinitions(published.definition, draft.definition)
  const hints = draft?.hints ?? []
  const unplaced = hints.filter(
    (hint) => !definition?.steps.some((step) => hint.startsWith(`${step.title}:`)),
  )

  return (
    <div className="flex flex-col gap-8">
      <Link to={skills} className={BACK}>Back to skills</Link>
      <PageHeader
        title={draft?.name || skill.name}
        description={draft?.purpose || skill.purpose}
        meta={<SkillBadges skill={skill} />}
      >
          {/* Below the title, not beside it: five buttons would squeeze it on a phone. */}
          <div className="flex flex-wrap gap-2">
            {can(PERMISSIONS.SKILL_UPDATE) && (
              <Button variant="secondary" size="sm" onClick={() => navigate('edit')}>
                {draft ? 'Edit draft' : 'Edit as a new draft'}
              </Button>
            )}
            {canPublish && published && skill.status !== 'active' && (
              <Button variant="secondary" size="sm" isLoading={status.isPending} onClick={() => status.mutate('active')}>
                Activate
              </Button>
            )}
            {canPublish && published && skill.status === 'active' && (
              <Button variant="secondary" size="sm" isLoading={status.isPending} onClick={() => status.mutate('paused')}>
                Pause
              </Button>
            )}
            {canPublish && skill.status !== 'archived' && (
              <Button variant="ghost" size="sm" onClick={() => status.mutate('archived')}>
                Archive
              </Button>
            )}
            {canPublish && skill.status === 'archived' && !published && (
              <Button variant="secondary" size="sm" onClick={() => status.mutate('active')}>
                Activate
              </Button>
            )}
            {/* Once published, its runs are a record: it can only be archived. */}
            {can(PERMISSIONS.SKILL_DELETE) && !published && (
              <Button variant="danger" size="sm" onClick={() => open('delete')}>
                Delete
              </Button>
            )}
          </div>
      </PageHeader>
      {status.isError && <InlineError>{errorMessage(status.error)}</InlineError>}

      {skill.needs_review && (
        <div className="flex flex-wrap items-center justify-between gap-3 border-l-2 border-warning pl-3">
          <p className="min-w-0 text-[14px] break-words text-fg">
            <span className="font-semibold">Needs review: </span>
            {skill.needs_review.reason}{' '}
            {skill.needs_review.document_id && (
              <DocumentLink documentId={skill.needs_review.document_id}>Open the document</DocumentLink>
            )}
          </p>
          {canPublish && (
            <Button variant="secondary" size="sm" onClick={() => open('dismiss')}>
              Dismiss
            </Button>
          )}
        </div>
      )}

      {draft && (
        <Section title={`Draft version ${draft.version}`}>
          <div className="flex flex-col gap-3">
            <p className="text-[13.5px] text-fg-subtle">
              {draft.origin === 'extracted' ? 'Drafted from documents. ' : ''}
              Check each rule against its quote before publishing.
              {published ? ` Version ${published.version} keeps running until then.` : ''}
            </p>
            {problems.length > 0 && (
              <div role="alert" id="publish-problems" className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-[13.5px] text-danger">
                <p className="font-semibold">This draft cannot be published yet:</p>
                <ul className="mt-1 list-disc pl-5">
                  {problems.map((problem) => (
                    <li key={problem}>{problem}</li>
                  ))}
                </ul>
              </div>
            )}
            {unplaced.map((hint) => (
              <p key={hint} className="border-l-2 border-warning pl-3 text-[13px] text-warning">
                Check this: {hint}
              </p>
            ))}
            {diff && (diff.other.length > 0 || diff.reordered) && (
              <p className="text-[13.5px] text-fg-subtle">
                Also changed: {[...diff.other, ...(diff.reordered ? ['order of steps'] : [])].join(', ')}.
              </p>
            )}
            {canPublish && (
              <div className="flex flex-wrap gap-2">
                <Button
                  onClick={() => open('publish')}
                  disabled={problems.length > 0}
                  aria-describedby={problems.length ? 'publish-problems' : undefined}
                >
                  Publish
                </Button>
                <Button variant="secondary" onClick={() => open('reject')}>
                  Reject
                </Button>
              </div>
            )}
          </div>
        </Section>
      )}

      {definition ? (
        <>
          <SkillSteps
            title={draft ? 'Steps in this draft' : 'Steps'}
            definition={definition}
            published={published?.definition}
            diff={diff}
            hints={hints}
          />
          <About definition={definition} />
        </>
      ) : (
        <p className="text-[14px] text-fg-muted">
          There is no draft and no published version. The history below shows what was rejected.
        </p>
      )}

      {can(PERMISSIONS.SKILL_EXECUTE) && published && (
        <Section title={`Run version ${published.version}`}>
          {skill.status === 'active' ? (
            <RunForm
              key={published.version}
              skillId={skillId}
              inputs={published.definition.inputs ?? []}
            />
          ) : (
            <p className="text-[13.5px] text-fg-muted">
              This procedure is {skill.status}, so it cannot be run.
            </p>
          )}
        </Section>
      )}
      <RecentRuns skillId={skillId} />
      <VersionHistory skillId={skillId} />

      {action && (
        <NoteDialog {...ACTIONS[action]} mutation={mutation} onClose={() => setAction(null)} />
      )}
    </div>
  )
}
