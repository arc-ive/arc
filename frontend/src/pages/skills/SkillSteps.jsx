import { Badge } from '../../components/ui/Badge.jsx'
import {
  STEP_KINDS,
  describeConditions,
  describeText,
  describeValue,
  humanize,
} from '../../lib/skillWords.js'
import { Quotes } from './sources.jsx'
import { useDocumentTitles } from './useDocumentTitles.js'

/** What one step does, in words. */
function StepRule({ step, definition }) {
  return (
    <div className="flex flex-col gap-1.5 text-[14px] leading-relaxed break-words text-fg-subtle">
      {step.when?.length > 0 && (
        <p>
          <span className="font-medium text-fg">Only when: </span>
          {describeConditions(step.when, definition)}
        </p>
      )}
      {step.kind === 'check' && (
        <>
          <p>
            <span className="font-medium text-fg">Must be true: </span>
            {describeConditions(step.require, definition)}
          </p>
          <p>
            <span className="font-medium text-fg">If not, refuse with: </span>
            {describeText(step.otherwise, definition)}
          </p>
        </>
      )}
      {step.kind === 'decide' && (
        <ul className="flex flex-col gap-1">
          {step.cases.map((item, i) => (
            <li key={i}>
              {i === 0 ? 'If ' : 'Else if '}
              {describeConditions(item.when, definition)}:{' '}
              <span className="font-medium text-fg">{describeValue(item.value, definition)}</span>
            </li>
          ))}
          <li>
            Otherwise:{' '}
            <span className="font-medium text-fg">{describeValue(step.default, definition)}</span>
          </li>
        </ul>
      )}
      {step.kind === 'tool' && (
        <>
          <p>
            <span className="font-medium text-fg">Uses the tool: </span>
            {humanize(step.tool)}
          </p>
          <ul>
            {Object.entries(step.input ?? {}).map(([name, value]) => (
              <li key={name}>
                {humanize(name)}:{' '}
                {typeof value === 'object'
                  ? describeText(JSON.stringify(value), definition)
                  : describeValue(value, definition)}
              </li>
            ))}
          </ul>
        </>
      )}
      {step.kind === 'approval' && (
        <p>
          <span className="font-medium text-fg">A person must approve: </span>
          {describeText(step.message, definition)}
        </p>
      )}
    </div>
  )
}

const CHANGE = { added: ['success', 'Added'], changed: ['info', 'Changed'] }

/**
 * The procedure, each rule next to the words it came from. With `diff`, marks what the draft
 * changes against the published version.
 */
export function SkillSteps({ title, definition, published, diff, hints = [] }) {
  const titles = useDocumentTitles(
    [...definition.steps, ...(published?.steps ?? [])].flatMap((step) =>
      (step.sources ?? []).map((source) => source.document_id),
    ),
  )

  return (
    <section>
      <h2 className="type-label mb-3 text-fg-muted">{title}</h2>
    <ol className="border-t border-line">
      {definition.steps.map((step, index) => {
        const change = diff?.changes[step.id]
        return (
          <li
            key={step.id}
            className="grid gap-x-8 gap-y-3 border-b border-line py-5 lg:grid-cols-2"
          >
            <div className="min-w-0">
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <span className="type-data text-fg-muted tabular-nums">{index + 1}</span>
                <h3 className="min-w-0 text-[15px] font-semibold break-words text-fg">
                  {step.title}
                </h3>
                <Badge size="sm">{STEP_KINDS[step.kind] ?? step.kind}</Badge>
                {change && (
                  <Badge size="sm" variant={CHANGE[change.change][0]}>
                    {CHANGE[change.change][1]}
                  </Badge>
                )}
              </div>
              <StepRule step={step} definition={definition} />
              {hints
                .filter((hint) => hint.startsWith(`${step.title}:`))
                .map((hint) => (
                  <p key={hint} className="mt-2 border-l-2 border-warning pl-3 text-[13px] text-warning">
                    Check this: {hint.slice(step.title.length + 1).trim()}
                  </p>
                ))}
              {change?.old && (
                <details className="mt-3 rounded-lg bg-surface-sunk px-3 py-2">
                  <summary className="cursor-pointer text-[13px] text-fg-muted">
                    Show the published version of this step
                  </summary>
                  <p className="my-2 text-[13px] font-medium text-fg">{change.old.title}</p>
                  <StepRule step={change.old} definition={published} />
                  <div className="mt-2">
                    <Quotes sources={change.old.sources ?? []} titles={titles} />
                  </div>
                </details>
              )}
            </div>
            <div className="min-w-0">
              {step.sources?.length ? (
                <Quotes sources={step.sources} titles={titles} />
              ) : (
                <p className="text-[13px] text-fg-muted">
                  No quote. A person wrote this step.
                </p>
              )}
            </div>
          </li>
        )
      })}
      {diff?.removed.map((step) => (
        <li key={step.id} className="grid gap-x-8 gap-y-3 border-b border-line py-5 lg:grid-cols-2">
          <div className="min-w-0">
            <div className="mb-2 flex flex-wrap items-center gap-2">
              <h3 className="text-[15px] font-semibold break-words text-fg-muted line-through">
                {step.title}
              </h3>
              <Badge size="sm" variant="danger">
                Removed
              </Badge>
            </div>
            <StepRule step={step} definition={published} />
          </div>
          <div className="min-w-0">
            <Quotes sources={step.sources ?? []} titles={titles} />
          </div>
        </li>
      ))}
    </ol>
    </section>
  )
}
