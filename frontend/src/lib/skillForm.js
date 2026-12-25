/** What the run form and the draft editor send to the server. */
import { referenceType } from './skillWords.js'

const NUMBER = /^-?\d+(\.\d+)?$/

/** Form strings to the typed values a skill's inputs declare. Empty optional fields are left out. */
export function toRunInputs(inputs, values) {
  const typed = {}
  const errors = {}
  for (const input of inputs) {
    const raw = String(values[input.name] ?? '').trim()
    if (!raw) {
      if (input.required) errors[input.name] = 'This is required.'
    } else if (input.type === 'number') {
      if (Number.isFinite(Number(raw))) typed[input.name] = Number(raw)
      else errors[input.name] = 'Enter a number.'
    } else {
      typed[input.name] = input.type === 'boolean' ? raw === 'true' : raw
    }
  }
  return { inputs: typed, errors }
}

function toType(value, type) {
  if (typeof value !== 'string') return value
  const text = value.trim()
  if (type === 'number' && NUMBER.test(text)) return Number(text)
  if (type === 'boolean' && (text === 'true' || text === 'false')) return text === 'true'
  return value
}

// shortcut: a typed "5" or "true" is stored as a number or boolean, so a decision cannot
// return those as text. Add a type picker if a company needs that.
const toLiteral = (value) => toType(toType(value, 'number'), 'boolean')

function toCondition(condition, definition, tools) {
  const { left, op, right } = condition
  if (op === 'exists') return { left, op }
  if (op === 'within_days') return { left, op, right: toType(right, 'number') }
  const type = referenceType(left, definition, tools)
  if (op === 'in') {
    const list = Array.isArray(right)
      ? right
      : String(right ?? '').split(',').map((item) => item.trim()).filter(Boolean)
    return { left, op, right: list.map((item) => toType(item, type)) }
  }
  return { left, op, right: toType(Array.isArray(right) ? right[0] : right, type) }
}

/** The editor keeps what was typed; this turns it into the stored types. */
export function toDefinition(definition, tools = []) {
  const all = (conditions) => (conditions ?? []).map((c) => toCondition(c, definition, tools))
  return {
    ...definition,
    steps: definition.steps.map((step) => ({
      ...step,
      when: all(step.when),
      ...(step.kind === 'check' && { require: all(step.require) }),
      ...(step.kind === 'decide' && {
        cases: step.cases.map((item) => ({ when: all(item.when), value: toLiteral(item.value) })),
        default: toLiteral(step.default),
      }),
    })),
    verify: all(definition.verify),
  }
}

/** A new name for an input, also wherever it is referred to. */
export function renameInput(definition, from, to) {
  const pattern = new RegExp(`^inputs\\.${from}$`)
  const walk = (value) => {
    if (typeof value === 'string') {
      return value.replace(pattern, `inputs.${to}`).replaceAll(`{inputs.${from}}`, `{inputs.${to}}`)
    }
    if (Array.isArray(value)) return value.map(walk)
    if (value && typeof value === 'object') {
      return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, walk(v)]))
    }
    return value
  }
  const next = walk(definition)
  return {
    ...next,
    inputs: next.inputs.map((input) => (input.name === from ? { ...input, name: to } : input)),
  }
}

/** A valid name from a label, unused among `taken`. */
export function nameFrom(label, taken) {
  const slug =
    String(label)
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '_')
      .replace(/^[^a-z]+|_+$/g, '')
      .slice(0, 36) || 'input'
  let name = slug
  for (let n = 2; taken.includes(name); n += 1) name = `${slug}_${n}`
  return name
}

/** A refused save as sentences that name the step or input instead of a path. */
export function readableErrors(error, definition) {
  const detail = error?.response?.data?.detail ?? error?.detail
  const titled = (text) =>
    String(text)
      .replace(/^Value error, /, '')
      .replace(/\bstep ([a-z][a-z0-9_]*)\b/g, (all, id) => {
        const step = definition?.steps?.find((item) => item.id === id)
        return step?.title ? `step "${step.title}"` : all
      })
  if (!Array.isArray(detail)) return [titled(detail || error?.message || 'Something went wrong')]
  return detail.map(({ loc = [], msg }) => {
    const path = loc.filter((part) => part !== 'body' && part !== 'definition')
    const where = []
    for (let i = 0; i < path.length; i += 1) {
      const part = path[i]
      if ((part === 'steps' || part === 'inputs' || part === 'cases') && typeof path[i + 1] === 'number') {
        where.push(`${{ steps: 'Step', inputs: 'Input', cases: 'case' }[part]} ${path[i + 1] + 1}`)
        i += 1
      } else if (typeof part === 'number') where.push(`number ${part + 1}`)
      else if (!['check', 'decide', 'tool', 'approval'].includes(part)) {
        where.push(String(part).replace(/_/g, ' '))
      }
    }
    const text = titled(msg)
    if (!where.length) return text.charAt(0).toUpperCase() + text.slice(1)
    const place = where.join(', ')
    return `${place.charAt(0).toUpperCase()}${place.slice(1)}: ${text}`
  })
}

/** The editor's copy of a stored definition, and back. */
export const toEditable = (definition) => ({
  outputs: {},
  verify: [],
  ...definition,
  inputs: (definition.inputs ?? []).map((input) => ({
    type: 'text',
    required: true,
    ...input,
    _choices: (input.choices ?? []).join(', '),
  })),
  steps: (definition.steps ?? []).map((step) => ({ when: [], ...step })),
})

export const fromEditable = (definition) => ({
  ...definition,
  inputs: definition.inputs.map(({ _new, _choices, ...input }) => ({
    ...input,
    choices:
      input.type === 'choice'
        ? _choices.split(',').map((c) => c.trim()).filter(Boolean)
        : [],
  })),
})

/** What a person answered, as the words the agent reads. */
export function answerText(inputs, typed) {
  return inputs
    .filter((input) => input.name in typed)
    .map((input) => {
      const value = typed[input.name]
      return `${input.label}: ${typeof value === 'boolean' ? (value ? 'yes' : 'no') : value}`
    })
    .join('\n')
}
