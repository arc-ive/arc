import { Button } from '../../components/ui/Button.jsx'
import { Input } from '../../components/ui/Input.jsx'
import { Select } from '../../components/ui/Select.jsx'
import { Textarea } from '../../components/ui/Textarea.jsx'
import { describeText, humanize, referenceLabel, referencesBefore } from '../../lib/skillWords.js'
import { ConditionsField } from './ConditionsField.jsx'

/** A text that may name values: pick one to add it, and read back how it will look. */
function TextWithValues({ value, onChange, definition, index, tools, multiline, label, ...props }) {
  const references = referencesBefore(definition, index, tools)
  const Field = multiline ? Textarea : Input
  return (
    <div className="flex flex-col gap-1.5">
      <Field
        label={label}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        {...(multiline && { rows: 2 })}
        {...props}
      />
      {references.length > 0 && (
        <Select
          aria-label={`Insert a value into ${label}`}
          value=""
          onChange={(e) => onChange(`${value}{${e.target.value}}`)}
          className="sm:w-64"
        >
          <option value="">Insert a value…</option>
          {references.map((reference) => (
            <option key={reference} value={reference}>
              {referenceLabel(reference, definition)}
            </option>
          ))}
        </Select>
      )}
      {value.includes('{') && (
        <p className="text-xs break-words text-fg-muted">
          Reads as: {describeText(value, definition)}
        </p>
      )}
    </div>
  )
}

function ToolFields({ step, update, tools, ...context }) {
  const schema = tools.find((tool) => tool.name === step.tool)?.input_schema
  const names = [...new Set([...Object.keys(schema?.properties ?? {}), ...Object.keys(step.input ?? {})])]
  const set = (name, text) => {
    const input = { ...step.input, [name]: text }
    if (text === '') delete input[name]
    update({ input })
  }
  return (
    <>
      <Select
        label="Tool"
        required
        value={step.tool}
        onChange={(e) => update({ tool: e.target.value, input: {} })}
      >
        <option value="">Choose a tool…</option>
        {step.tool && !tools.some((t) => t.name === step.tool) && (
          <option value={step.tool}>{humanize(step.tool)}</option>
        )}
        {tools.map((tool) => (
          <option key={tool.name} value={tool.name}>
            {humanize(tool.name)}
          </option>
        ))}
      </Select>
      {names.map((name) => {
        const value = step.input?.[name]
        return (
          <TextWithValues
            key={name}
            {...context}
            tools={tools}
            label={humanize(name)}
            required={schema?.required?.includes(name)}
            value={value === undefined ? '' : typeof value === 'object' ? JSON.stringify(value) : String(value)}
            onChange={(text) => set(name, text)}
          />
        )
      })}
    </>
  )
}

/** The fields of one step, by kind. */
export function StepFields({ step, update, definition, index, tools }) {
  const context = { definition, index, tools }
  const shown = (value) => String(value ?? '')
  return (
    <div className="flex flex-col gap-4">
      {step.kind === 'check' && (
        <>
          <ConditionsField
            {...context}
            legend="Must be true"
            min={1}
            value={step.require}
            onChange={(require) => update({ require })}
          />
          <TextWithValues
            {...context}
            multiline
            required
            label="If not, refuse with"
            value={step.otherwise}
            onChange={(otherwise) => update({ otherwise })}
          />
        </>
      )}
      {step.kind === 'decide' && (
        <>
          {step.cases.map((item, i) => {
            const setCase = (change) =>
              update({ cases: step.cases.map((c, n) => (n === i ? { ...c, ...change } : c)) })
            return (
              <div key={i} className="flex flex-col gap-3 border-l-2 border-line pl-3">
                <ConditionsField
                  {...context}
                  legend={`Case ${i + 1}: if`}
                  min={1}
                  value={item.when}
                  onChange={(when) => setCase({ when })}
                />
                <Input
                  label={`Case ${i + 1}: result`}
                  required
                  value={shown(item.value)}
                  onChange={(e) => setCase({ value: e.target.value })}
                />
                {step.cases.length > 1 && (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="self-start"
                    onClick={() => update({ cases: step.cases.filter((_, n) => n !== i) })}
                  >
                    Remove case {i + 1}
                  </Button>
                )}
              </div>
            )
          })}
          <Button
            variant="ghost"
            size="sm"
            className="self-start"
            onClick={() => update({ cases: [...step.cases, { when: [], value: '' }] })}
          >
            Add case
          </Button>
          <Input
            label="Otherwise the result is"
            required
            value={shown(step.default)}
            onChange={(e) => update({ default: e.target.value })}
          />
        </>
      )}
      {step.kind === 'tool' && <ToolFields {...context} step={step} update={update} />}
      {step.kind === 'approval' && (
        <TextWithValues
          {...context}
          multiline
          required
          label="Ask the approver"
          value={step.message}
          onChange={(message) => update({ message })}
        />
      )}
      <ConditionsField
        {...context}
        legend="Do this step only when (optional)"
        value={step.when}
        onChange={(when) => update({ when })}
      />
      {step.sources?.length > 0 && (
        <p className="text-xs text-fg-muted">
          Keeps its {step.sources.length === 1 ? 'quote' : `${step.sources.length} quotes`} from the
          documents.
        </p>
      )}
    </div>
  )
}
