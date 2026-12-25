import { X } from 'lucide-react'
import { Button } from '../../components/ui/Button.jsx'
import { Checkbox } from '../../components/ui/Checkbox.jsx'
import { IconButton } from '../../components/ui/IconButton.jsx'
import { Input } from '../../components/ui/Input.jsx'
import { Select } from '../../components/ui/Select.jsx'
import { humanize, referenceLabel, referenceType, referencesBefore } from '../../lib/skillWords.js'

const OPERATORS = {
  number: ['eq', 'ne', 'gt', 'gte', 'lt', 'lte', 'in', 'exists'],
  date: ['within_days', 'eq', 'ne', 'gt', 'gte', 'lt', 'lte', 'exists'],
  boolean: ['eq', 'ne', 'exists'],
  text: ['eq', 'ne', 'in', 'exists'],
  choice: ['eq', 'ne', 'in', 'exists'],
}

const LABELS = {
  eq: 'is',
  ne: 'is not',
  gt: 'is more than',
  gte: 'is at least',
  lt: 'is less than',
  lte: 'is at most',
  in: 'is one of',
  exists: 'has a value',
  within_days: 'is within the last (days)',
}
const DATE_LABELS = {
  gt: 'is after',
  gte: 'is on or after',
  lt: 'is before',
  lte: 'is on or before',
}

function RightSide({ condition, type, choices, onChange }) {
  const { op, right } = condition
  const label = 'Value'
  if (op === 'exists') return null
  if (op === 'in' && type === 'choice') {
    const picked = [right ?? []].flat()
    return (
      <fieldset className="flex flex-wrap gap-x-4 gap-y-2 pt-6">
        <legend className="sr-only">{label}</legend>
        {choices.map((choice) => (
          <Checkbox
            key={choice}
            label={humanize(choice)}
            checked={picked.includes(choice)}
            onChange={(e) =>
              onChange(e.target.checked ? [...picked, choice] : picked.filter((c) => c !== choice))
            }
          />
        ))}
      </fieldset>
    )
  }
  // A value taken from another field is edited as text.
  const reference = typeof right === 'string' && right.includes('{')
  const value = Array.isArray(right) ? right.join(', ') : String(right ?? '')
  if (!reference && (type === 'boolean' || (type === 'choice' && op !== 'in'))) {
    const options = type === 'boolean' ? ['true', 'false'] : choices
    return (
      <Select label={label} value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">Choose…</option>
        {options.map((option) => (
          <option key={option} value={option}>
            {type === 'boolean' ? (option === 'true' ? 'Yes' : 'No') : humanize(option)}
          </option>
        ))}
      </Select>
    )
  }
  return (
    <Input
      label={op === 'within_days' ? 'Days' : label}
      type={type === 'date' && !reference && op !== 'within_days' ? 'date' : 'text'}
      inputMode={type === 'number' || op === 'within_days' ? 'decimal' : undefined}
      hint={op === 'in' ? 'Separate with commas.' : undefined}
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  )
}

/** A list of comparisons that must all hold, built from selects. */
export function ConditionsField({ legend, value = [], onChange, definition, index, tools, min = 0 }) {
  const references = referencesBefore(definition, index, tools)
  const typeOf = (reference) => referenceType(reference, definition, tools)
  const fresh = (left) => {
    const op = OPERATORS[typeOf(left)][0]
    return { left, op, right: op === 'exists' ? null : '' }
  }
  const set = (i, next) => onChange(value.map((c, n) => (n === i ? next : c)))

  return (
    <fieldset className="flex min-w-0 flex-col gap-3">
      <legend className="mb-2 text-[13px] font-medium text-fg-subtle">{legend}</legend>
      {value.map((condition, i) => {
        const type = typeOf(condition.left)
        const input = definition.inputs.find((x) => `inputs.${x.name}` === condition.left)
        const operators = OPERATORS[type].includes(condition.op)
          ? OPERATORS[type]
          : [...OPERATORS[type], condition.op]
        return (
          <div key={i} className="flex items-start gap-2">
            <div className="grid min-w-0 flex-1 gap-2 sm:grid-cols-3">
              <Select label="When" value={condition.left} onChange={(e) => set(i, fresh(e.target.value))}>
                {!references.includes(condition.left) && (
                  <option value={condition.left}>
                    {referenceLabel(condition.left, definition)}
                  </option>
                )}
                {references.map((reference) => (
                  <option key={reference} value={reference}>
                    {referenceLabel(reference, definition)}
                  </option>
                ))}
              </Select>
              <Select
                label="Comparison"
                value={condition.op}
                onChange={(e) =>
                  set(i, {
                    left: condition.left,
                    op: e.target.value,
                    right: e.target.value === 'exists' ? null : '',
                  })
                }
              >
                {operators.map((op) => (
                  <option key={op} value={op}>
                    {(type === 'date' && DATE_LABELS[op]) || LABELS[op]}
                  </option>
                ))}
              </Select>
              <RightSide
                condition={condition}
                type={type}
                choices={input?.choices ?? []}
                onChange={(right) => set(i, { ...condition, right })}
              />
            </div>
            {value.length > min && (
              <IconButton
                label={`Remove condition ${i + 1}`}
                size="sm"
                className="mt-6"
                onClick={() => onChange(value.filter((_, n) => n !== i))}
              >
                <X className="size-4" />
              </IconButton>
            )}
          </div>
        )
      })}
      <Button
        variant="ghost"
        size="sm"
        className="self-start"
        disabled={!references.length || value.length >= 10}
        onClick={() => onChange([...value, fresh(references[0])])}
      >
        Add condition
      </Button>
      {!references.length && (
        <p className="text-xs text-fg-muted">Add an input first to build a condition on it.</p>
      )}
    </fieldset>
  )
}
