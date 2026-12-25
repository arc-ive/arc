import { describe, it, expect } from 'vitest'
import { describeCondition } from './skillWords.js'
import { diffDefinitions } from './skillDiff.js'
import {
  answerText,
  readableErrors,
  renameInput,
  toDefinition,
  toRunInputs,
} from './skillForm.js'

const inputs = [
  { name: 'amount', label: 'Amount', type: 'number', required: true },
  { name: 'delivered_on', label: 'Delivery date', type: 'date', required: true },
  { name: 'damaged', label: 'Damaged', type: 'boolean', required: false },
]
const steps = [
  {
    id: 'route',
    kind: 'decide',
    title: 'Who decides',
    cases: [{ when: [{ left: 'inputs.amount', op: 'gt', right: 10000 }], value: 'manager' }],
    default: 'automatic',
  },
]
const definition = { inputs, steps }

describe('conditions in words', () => {
  it.each([
    [{ left: 'inputs.amount', op: 'gt', right: 10000 }, 'Amount is more than 10,000'],
    [{ left: 'inputs.delivered_on', op: 'within_days', right: 30 }, 'Delivery date is within the last 30 days'],
    [{ left: 'inputs.delivered_on', op: 'lt', right: '2026-01-31' }, 'Delivery date is before 2026-01-31'],
    [{ left: 'inputs.damaged', op: 'eq', right: true }, 'Damaged is yes'],
    [{ left: 'steps.route.value', op: 'in', right: ['manager', 'head_office'] }, 'The result of "Who decides" is one of manager or head office'],
    [{ left: 'inputs.amount', op: 'exists' }, 'Amount has a value'],
  ])('%o', (condition, words) => {
    expect(describeCondition(condition, definition)).toBe(words)
  })
})

it('marks added, changed and removed steps against the published version', () => {
  const step = (id, title) => ({ id, kind: 'approval', title, message: 'Ok?' })
  const diff = diffDefinitions(
    { inputs, steps: [step('a', 'A'), step('b', 'B'), step('c', 'C')] },
    { inputs, steps: [step('a', 'A'), step('b', 'B2'), step('d', 'D')] },
  )
  expect(Object.fromEntries(Object.entries(diff.changes).map(([k, v]) => [k, v.change]))).toEqual({
    b: 'changed',
    d: 'added',
  })
  expect(diff.removed.map((s) => s.id)).toEqual(['c'])
  expect(diff.reordered).toBe(false)
})

describe('run inputs', () => {
  it('sends numbers and booleans as such and leaves empty optional ones out', () => {
    expect(toRunInputs(inputs, { amount: '250', delivered_on: '2026-01-31', damaged: '' })).toEqual({
      inputs: { amount: 250, delivered_on: '2026-01-31' },
      errors: {},
    })
    expect(toRunInputs(inputs, { amount: '0', delivered_on: 'x', damaged: 'false' }).inputs.damaged).toBe(false)
  })

  it('reports missing and unreadable values', () => {
    expect(toRunInputs(inputs, { amount: 'ten' }).errors).toEqual({
      amount: 'Enter a number.',
      delivered_on: 'This is required.',
    })
  })

  it('writes an answer to the agent in words', () => {
    expect(answerText(inputs, { amount: 250, damaged: false })).toBe('Amount: 250\nDamaged: no')
  })
})

describe('saving an edited definition', () => {
  const sources = [{ document_id: 'doc', quote: 'Over 10000 needs a manager.' }]

  it('stores typed values and keeps the quotes', () => {
    const saved = toDefinition({
      inputs,
      steps: [
        {
          id: 'limit',
          kind: 'check',
          title: 'Limit',
          sources,
          when: [{ left: 'inputs.damaged', op: 'eq', right: 'true' }],
          require: [{ left: 'inputs.amount', op: 'in', right: '1, 2' }],
          otherwise: 'No',
        },
      ],
    })
    expect(saved.steps[0].when[0].right).toBe(true)
    expect(saved.steps[0].require[0].right).toEqual([1, 2])
    expect(saved.steps[0].sources).toBe(sources)
  })

  it('renames an input wherever it is referred to', () => {
    const next = renameInput(
      {
        inputs,
        steps: [{ ...steps[0], cases: steps[0].cases }],
        outputs: { total: 'Total {inputs.amount}' },
      },
      'amount',
      'total',
    )
    expect(next.inputs[0].name).toBe('total')
    expect(next.steps[0].cases[0].when[0].left).toBe('inputs.total')
    expect(next.outputs.total).toBe('Total {inputs.total}')
  })

  it('turns a refused save into readable sentences', () => {
    expect(
      readableErrors(
        {
          detail: [
            { loc: ['body', 'definition', 'steps', 0, 'check', 'title'], msg: 'Field required' },
            { loc: ['body', 'definition'], msg: 'Value error, step route: there is no input x' },
          ],
        },
        definition,
      ),
    ).toEqual(['Step 1, title: Field required', 'Step "Who decides": there is no input x'])
  })
})
