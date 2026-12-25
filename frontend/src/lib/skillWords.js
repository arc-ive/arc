/** A skill definition in plain words, so a reviewer never reads operators or references. */

export function humanize(value) {
  const words = String(value ?? '').replace(/_/g, ' ').trim()
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : ''
}

/** What a reference like `inputs.amount` or `steps.route.value` stands for. */
export function referenceLabel(reference, definition) {
  const [root, name, field] = String(reference).split('.')
  if (root === 'inputs') {
    return definition.inputs?.find((input) => input.name === name)?.label || humanize(name)
  }
  const step = definition.steps?.find((item) => item.id === name)
  const title = step?.title || humanize(name)
  return step?.kind === 'decide' ? `the result of "${title}"` : `${humanize(field)} from "${title}"`
}

/** Text with `{inputs.x}` shown as `[Label]`. */
export function describeText(text, definition) {
  return String(text ?? '').replace(
    /\{([^{}]*)\}/g,
    (_, reference) => `[${referenceLabel(reference, definition)}]`,
  )
}

/** The type of the value a reference names, as far as the definition says. */
export function referenceType(reference, definition, tools = []) {
  const [root, name, field] = String(reference).split('.')
  if (root === 'inputs') return definition.inputs?.find((i) => i.name === name)?.type ?? 'text'
  const step = definition.steps?.find((item) => item.id === name)
  if (step?.kind === 'decide') {
    return typeof step.default === 'number' || typeof step.default === 'boolean'
      ? typeof step.default
      : 'text'
  }
  const schema = tools.find((tool) => tool.name === step?.tool)?.output_schema
  const type = schema?.properties?.[field]?.type
  if (type === 'integer' || type === 'number') return 'number'
  return type === 'boolean' ? 'boolean' : 'text'
}

export function describeValue(value, definition) {
  if (typeof value === 'boolean') return value ? 'yes' : 'no'
  if (typeof value === 'number') return value.toLocaleString()
  const text = String(value ?? '')
  if (text.includes('{')) return describeText(text, definition)
  // Choice values are stored as identifiers.
  return /^[a-z0-9]+(_[a-z0-9]+)+$/.test(text) ? text.replace(/_/g, ' ') : text
}

const WORDS = {
  eq: 'is',
  ne: 'is not',
  gt: 'is more than',
  gte: 'is at least',
  lt: 'is less than',
  lte: 'is at most',
}
const DATE_WORDS = {
  gt: 'is after',
  gte: 'is on or after',
  lt: 'is before',
  lte: 'is on or before',
}

function listOf(items) {
  if (items.length < 2) return items.join('')
  return `${items.slice(0, -1).join(', ')} or ${items.at(-1)}`
}

export function describeCondition({ left, op, right }, definition) {
  const label = referenceLabel(left, definition)
  const subject = label.charAt(0).toUpperCase() + label.slice(1)
  if (op === 'exists') return `${subject} has a value`
  if (op === 'within_days') return `${subject} is within the last ${describeValue(right, definition)} days`
  if (op === 'in') {
    return `${subject} is one of ${listOf([right].flat().map((v) => describeValue(v, definition)))}`
  }
  const words = (referenceType(left, definition) === 'date' && DATE_WORDS[op]) || WORDS[op] || op
  return `${subject} ${words} ${describeValue(right, definition)}`
}

export const describeConditions = (conditions, definition) =>
  (conditions ?? []).map((c) => describeCondition(c, definition)).join(', and ')

export const STEP_KINDS = {
  check: 'Check',
  decide: 'Decide',
  tool: 'Tool',
  approval: 'Approval',
}

export const INPUT_TYPES = {
  text: 'Text',
  number: 'Number',
  boolean: 'Yes or no',
  date: 'Date',
  choice: 'Choice from a list',
}

/** Values a condition can ask about at this point: inputs and what earlier steps produced. */
export function referencesBefore(definition, index, tools) {
  const references = definition.inputs.map((input) => `inputs.${input.name}`)
  for (const step of definition.steps.slice(0, index)) {
    if (step.kind === 'decide') references.push(`steps.${step.id}.value`)
    if (step.kind === 'tool') {
      const schema = tools.find((tool) => tool.name === step.tool)?.output_schema
      references.push(...Object.keys(schema?.properties ?? {}).map((f) => `steps.${step.id}.${f}`))
    }
  }
  return references
}
